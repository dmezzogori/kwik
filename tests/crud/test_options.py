"""
What each call of a CRUD class loads: `select_options`, `list_options`, `update_options` and the `options` of one call.

A `with_loader_criteria` of `select_options` says which rows there are, so it counts in every call, whatever it loads.
Also in the statement that `filtered` gives back, which an application may run inside of another one.
"""

import re
from contextlib import nullcontext
from functools import partial, partialmethod
from http import HTTPStatus
from types import new_class
from typing import TYPE_CHECKING, Any, ClassVar
from unittest.mock import AsyncMock

import pytest
from pydantic import BaseModel, ConfigDict
from sqlalchemy import (
    Column,
    ColumnElement,
    ForeignKey,
    String,
    Table,
    event,
    false,
    func,
    inspect,
    literal,
    select,
    text,
    union,
    update,
)
from sqlalchemy.exc import IntegrityError, InvalidRequestError, NoResultFound, StatementError
from sqlalchemy.ext.associationproxy import association_proxy
from sqlalchemy.orm import (
    Mapped,
    aliased,
    joinedload,
    mapped_column,
    query_expression,
    relationship,
    selectinload,
    synonym,
    undefer,
    with_expression,
    with_loader_criteria,
    with_polymorphic,
)
from sqlalchemy.util import await_

from kwik.core.enum import Permissions
from kwik.crud import (
    AutoCRUD,
    Context,
    CRUDPermissions,
    CRUDRoles,
    CRUDUsers,
    NoUserCtx,
    UserCtx,
    crud_permissions,
    crud_roles,
    crud_users,
)
from kwik.exceptions import (
    AuthenticationFailedError,
    DuplicatedEntityError,
    EntityNotFoundError,
    UserNotFoundError,
)
from kwik.models import Base, PermissionColumns, RoleColumns, UserColumns
from kwik.schemas import UserRegistration
from kwik.seed import seed_admin_user
from kwik.testing import Scenario, captured_statements, using
from tests.app_models import Permission, Role, User
from tests.crud.models_for_tests import Folder

if TYPE_CHECKING:
    from collections.abc import Callable, Sequence

    from sqlalchemy import Select
    from sqlalchemy.orm import InstrumentedAttribute, Session
    from sqlalchemy.sql.base import ExecutableOption

    from kwik.database import KwikAsyncSession
    from kwik.settings import BaseKwikSettings
    from kwik.testing import IdentityAwareTestClient
    from kwik.testing.fixtures.factories import RoleFactory, UserFactory

MANY = 100
HIDDEN = "hidden"
SHOWN = "shown"
NEW = "new"
UNSAVED = "not saved yet"
PAST = "written past the session"
PASSWORD = "a-password-of-a-test"
RELATIONSHIPS = ("room", "items", "slips", "lid", "tags", "seen", "stamps")

_tags_of_boxes = Table(
    "kwik_test_options_box_tag",
    Base.metadata,
    Column("box_id", ForeignKey("kwik_test_options_box.id"), primary_key=True),
    Column("tag_id", ForeignKey("kwik_test_options_tag.id"), primary_key=True),
)


_IN_NO_BOX = _tags_of_boxes.c.box_id.is_(None)


class Room(Base):
    """A room, in which boxes are."""

    __tablename__ = "kwik_test_options_room"

    id: Mapped[int] = mapped_column(primary_key=True)
    boxes: Mapped[list[Box]] = relationship(back_populates="room", lazy="raise", order_by="Box.id")


class JarLabel(Base):
    """A label, which goes with the one jar that has it."""

    __tablename__ = "kwik_test_options_label"

    id: Mapped[int] = mapped_column(primary_key=True)
    name: Mapped[str] = mapped_column(String(100))


class Jar(Base):
    """A jar, which refers to its label."""

    __tablename__ = "kwik_test_options_jar"

    id: Mapped[int] = mapped_column(primary_key=True)
    name: Mapped[str] = mapped_column(String(100))
    label_id: Mapped[int | None] = mapped_column(ForeignKey(JarLabel.id))
    label: Mapped[JarLabel | None] = relationship(cascade="all, delete-orphan", single_parent=True, lazy="raise")


class Box(Base):
    """A box with a relationship of each kind that a deletion goes by, and three that it leaves alone."""

    __tablename__ = "kwik_test_options_box"

    id: Mapped[int] = mapped_column(primary_key=True)
    name: Mapped[str] = mapped_column(String(100))
    room_id: Mapped[int | None] = mapped_column(ForeignKey(Room.id))
    room: Mapped[Room | None] = relationship(back_populates="boxes", lazy="raise")
    items: Mapped[list[Item]] = relationship(cascade="all, delete-orphan", lazy="raise", order_by="Item.id")
    slips: Mapped[list[Slip]] = relationship(lazy="raise", order_by="Slip.id")
    lid: Mapped[Lid | None] = relationship(cascade="all, delete-orphan", lazy="raise")
    tags: Mapped[list[Tag]] = relationship(secondary=_tags_of_boxes, lazy="raise", order_by="Tag.id")
    seen: Mapped[list[Item]] = relationship(viewonly=True, lazy="raise", order_by="Item.id")
    stamps: Mapped[list[Stamp]] = relationship(cascade="all, delete", passive_deletes=True, lazy="raise")
    things = synonym("items")
    tag_names = association_proxy("tags", "name", creator=lambda name: Tag(name=name))


class Item(Base):
    """An item in a box, which goes with it."""

    __tablename__ = "kwik_test_options_item"

    id: Mapped[int] = mapped_column(primary_key=True)
    name: Mapped[str] = mapped_column(String(100))
    box_id: Mapped[int] = mapped_column(ForeignKey(Box.id))


class Slip(Base):
    """A slip of paper about a box, which stays without it."""

    __tablename__ = "kwik_test_options_slip"

    id: Mapped[int] = mapped_column(primary_key=True)
    name: Mapped[str] = mapped_column(String(100))
    box_id: Mapped[int | None] = mapped_column(ForeignKey(Box.id))


class Lid(Base):
    """The lid of a box."""

    __tablename__ = "kwik_test_options_lid"

    id: Mapped[int] = mapped_column(primary_key=True)
    box_id: Mapped[int] = mapped_column(ForeignKey(Box.id))


class Tag(Base):
    """A tag, which many boxes have."""

    __tablename__ = "kwik_test_options_tag"

    id: Mapped[int] = mapped_column(primary_key=True)
    name: Mapped[str] = mapped_column(String(100))


class Stamp(Base):
    """A stamp on a box, which the database deletes with it."""

    __tablename__ = "kwik_test_options_stamp"

    id: Mapped[int] = mapped_column(primary_key=True)
    name: Mapped[str] = mapped_column(String(100))
    box_id: Mapped[int] = mapped_column(ForeignKey(Box.id, ondelete="CASCADE"))


class Marked:
    """What has a mark, by which a criteria may go."""

    mark: Mapped[str] = mapped_column(String(100), default=SHOWN)


class Kept(Marked, Base):
    """What is kept: a base class without a table."""

    __abstract__ = True


class Parcel(Kept):
    """A parcel, of one of several kinds."""

    __tablename__ = "kwik_test_options_parcel"
    __mapper_args__: ClassVar = {"polymorphic_on": "kind", "polymorphic_identity": "parcel"}

    id: Mapped[int] = mapped_column(primary_key=True)
    kind: Mapped[str] = mapped_column(String(100))


class Crate(Parcel):
    """A crate, which has a table of its own beside that of the parcels."""

    __tablename__ = "kwik_test_options_crate"
    __mapper_args__: ClassVar = {"polymorphic_identity": "crate"}

    id: Mapped[int] = mapped_column(ForeignKey(Parcel.id), primary_key=True)
    lining: Mapped[str] = mapped_column(String(100))
    straps: Mapped[list[Strap]] = relationship(cascade="all, delete-orphan", lazy="raise")


class Strap(Base):
    """A strap around a crate."""

    __tablename__ = "kwik_test_options_strap"

    id: Mapped[int] = mapped_column(primary_key=True)
    crate_id: Mapped[int] = mapped_column(ForeignKey(Crate.id))


class Sack(Parcel):
    """A sack, which is in the table of the parcels, and may be in a van."""

    __mapper_args__: ClassVar = {"polymorphic_identity": "sack"}

    van_id: Mapped[int | None] = mapped_column(ForeignKey("kwik_test_options_van.id"))


class Van(Base):
    """A van with sacks, which go with it."""

    __tablename__ = "kwik_test_options_van"

    id: Mapped[int] = mapped_column(primary_key=True)
    sacks: Mapped[list[Sack]] = relationship(cascade="all, delete-orphan", lazy="raise")


class NamedParcel(Base):
    """A parcel as a subquery gives it, and no table."""

    __table__ = select(Parcel.__table__).where(Parcel.__table__.c.kind != NEW).subquery("kwik_test_options_named")


class Ticket(Marked, Base):
    """A ticket of a desk."""

    __tablename__ = "kwik_test_options_ticket"

    id: Mapped[int] = mapped_column(primary_key=True)
    desk_id: Mapped[int] = mapped_column(ForeignKey("kwik_test_options_desk.id"))
    stubs: Mapped[list[Stub]] = relationship(cascade="all, delete-orphan", lazy="raise")


class Stub(Marked, Base):
    """What is left of a ticket, which goes with it."""

    __tablename__ = "kwik_test_options_stub"

    id: Mapped[int] = mapped_column(primary_key=True)
    stub_of_id: Mapped[int] = mapped_column(ForeignKey(Ticket.id))


class Desk(Base):
    """A desk with a name of its own, and its tickets twice: the mapping loads the second with a join."""

    __tablename__ = "kwik_test_options_desk"

    id: Mapped[int] = mapped_column(primary_key=True)
    name: Mapped[str] = mapped_column(String(100), unique=True)
    tickets: Mapped[list[Ticket]] = relationship(cascade="all, delete-orphan", lazy="raise")
    shown: Mapped[list[Ticket]] = relationship(viewonly=True, lazy="joined")


class Photo(Marked, Base):
    """A photo on a leaf."""

    __tablename__ = "kwik_test_options_photo"

    id: Mapped[int] = mapped_column(primary_key=True)
    leaf_id: Mapped[int] = mapped_column(ForeignKey("kwik_test_options_leaf.id"))


class Mount(Marked, Base):
    """A mount on a leaf."""

    __tablename__ = "kwik_test_options_mount"

    id: Mapped[int] = mapped_column(primary_key=True)
    leaf_id: Mapped[int] = mapped_column(ForeignKey("kwik_test_options_leaf.id"))


class Leaf(Base):
    """A leaf of an album, whose photos the mapping loads by a select and whose mounts by a join."""

    __tablename__ = "kwik_test_options_leaf"

    id: Mapped[int] = mapped_column(primary_key=True)
    album_id: Mapped[int] = mapped_column(ForeignKey("kwik_test_options_album.id"))
    photos: Mapped[list[Photo]] = relationship(cascade="all, delete-orphan", lazy="selectin")
    mounts: Mapped[list[Mount]] = relationship(cascade="all, delete-orphan", lazy="joined")


class Album(Base):
    """An album of leaves."""

    __tablename__ = "kwik_test_options_album"

    id: Mapped[int] = mapped_column(primary_key=True)
    leaves: Mapped[list[Leaf]] = relationship(cascade="all, delete-orphan", lazy="raise")


class Tray(Base):
    """A tray, with a value that only an option of a select fills."""

    __tablename__ = "kwik_test_options_tray"

    id: Mapped[int] = mapped_column(primary_key=True)
    name: Mapped[str] = mapped_column(String(100))
    withdrawn: Mapped[bool | None] = query_expression()
    lent: Mapped[bool | None] = query_expression(default_expr=false())
    inlay: Mapped[Inlay | None] = relationship(cascade="all, delete-orphan", lazy="raise")


class Inlay(Base):
    """The inlay of a tray, which has one at the most."""

    __tablename__ = "kwik_test_options_inlay"

    id: Mapped[int] = mapped_column(primary_key=True)
    tray_id: Mapped[int] = mapped_column(ForeignKey(Tray.id), unique=True)


class NewBox(BaseModel):
    """What is needed for a box."""

    name: str


class BoxChange(BaseModel):
    """What an update may change."""

    name: str | None = None


class BoxItems(BaseModel):
    """An update that replaces the items, and says nothing else."""

    model_config = ConfigDict(arbitrary_types_allowed=True)

    items: list[Item]


class Boxes(AutoCRUD[NoUserCtx, Box, NewBox, BoxChange, int]):
    """The boxes, without options."""

    list_allowed_fields: ClassVar[set[str]] = {"name"}


class BoxesWithOptions(Boxes):
    """The boxes, with another option for each purpose."""

    select_options = (selectinload(Box.items),)
    list_options = (selectinload(Box.slips),)
    update_options = (selectinload(Box.tags),)


class ShownBoxes(Boxes):
    """Leaves out the boxes and the items that are hidden, in every list too."""

    select_options = (
        with_loader_criteria(Box, Box.name != HIDDEN),
        with_loader_criteria(Item, Item.name != HIDDEN),
        selectinload(Box.slips),
    )
    list_options = ()


class Items(AutoCRUD[NoUserCtx, Item, NewBox, BoxChange, int]):
    """The items, without the hidden ones."""

    select_options = (with_loader_criteria(Item, Item.name != HIDDEN),)


class Vans(AutoCRUD[NoUserCtx, Van, NewBox, BoxChange, int]):
    """The vans."""


class BoxesWithShownItems(Boxes):
    """The boxes, where only a criteria for their items is."""

    select_options = (with_loader_criteria(Item, Item.name != HIDDEN),)


class Parcels(AutoCRUD[NoUserCtx, Parcel, NewBox, BoxChange, int]):
    """The parcels, where only a criteria for the crates is, which are some of them."""

    select_options = (with_loader_criteria(Crate, Crate.lining != HIDDEN),)


class Sacks(AutoCRUD[NoUserCtx, Sack, NewBox, BoxChange, int]):
    """The sacks, without the hidden ones, by a criteria for all parcels."""

    select_options = (with_loader_criteria(Parcel, Parcel.mark != HIDDEN, include_aliases=True),)


class NamedParcels(AutoCRUD[NoUserCtx, NamedParcel, NewBox, BoxChange, int]):
    """The parcels of a subquery, without the hidden ones."""

    select_options = (with_loader_criteria(NamedParcel, NamedParcel.mark != HIDDEN),)


class Crates(AutoCRUD[NoUserCtx, Crate, NewBox, BoxChange, int]):
    """The crates, without options."""


class CratesByClass(Crates):
    """Leaves out the hidden crates by a criteria for their class."""

    select_options = (with_loader_criteria(Crate, Crate.lining != HIDDEN),)


class CratesByMixin(Crates):
    """Leaves them out by a criteria for a mixin of the class."""

    select_options = (with_loader_criteria(Marked, lambda cls: cls.mark != HIDDEN, include_aliases=True),)


class CratesByBase(Crates):
    """Leaves them out by a criteria for the base class, which has a table of its own."""

    select_options = (with_loader_criteria(Parcel, Parcel.mark != HIDDEN, include_aliases=True),)


def _fails_for_the_crates(cls: type[Marked]) -> ColumnElement[bool]:
    """Raise an error of its own where the condition is wanted for the crates, as a rule with a mistake in it does."""
    if cls is Crate:
        msg = "the rule of the application"
        raise TypeError(msg)
    return cls.mark != HIDDEN


class CratesByRule(Crates):
    """Has a criteria whose function fails once SQLAlchemy, or kwik, asks it about the crates."""

    select_options = (with_loader_criteria(Marked, _fails_for_the_crates, include_aliases=True),)


class CratesInLists(Crates):
    """Leaves them out of the lists alone."""

    list_options = (with_loader_criteria(Crate, Crate.lining != HIDDEN),)


class CratesByTwo(Crates):
    """Leaves out the hidden crates and the new ones, by two criteria for their class."""

    select_options = (
        with_loader_criteria(Crate, Crate.lining != HIDDEN),
        with_loader_criteria(Crate, Crate.mark != NEW),
    )


class NoCrates(Crates):
    """Leaves out every crate, by a criteria that names no table."""

    select_options = (with_loader_criteria(Crate, false()),)


class CratesByVariable(Crates):
    """Leaves out the crates that have the mark that the object names at the moment."""

    left_out = HIDDEN

    @property
    def select_options(self) -> tuple[ExecutableOption, ...]:
        """Return the criteria with the mark of this moment, in a variable of the lambda."""
        mark = self.left_out
        return (with_loader_criteria(Crate, lambda cls: cls.mark != mark),)


class Trays(AutoCRUD[NoUserCtx, Tray, NewBox, BoxChange, int]):
    """The trays, with a value by which an override refuses some of them."""

    select_options = (with_expression(Tray.withdrawn, Tray.name == HIDDEN),)


class TraysByIfExist(Trays):
    """An override of `get_if_exist` does not find those that are withdrawn."""

    async def get_if_exist(
        self, *, entity_id: int, context: NoUserCtx, options: Sequence[ExecutableOption] | None = None
    ) -> Tray:
        """Refuse a withdrawn tray."""
        tray = await super().get_if_exist(entity_id=entity_id, context=context, options=options)
        if tray.withdrawn:
            raise self.not_found_error(entity_id)
        return tray


class TraysByGet(Trays):
    """An override of `get` does not find them."""

    async def get(
        self, *, entity_id: int, context: NoUserCtx, options: Sequence[ExecutableOption] | None = None
    ) -> Tray | None:
        """Return no withdrawn tray."""
        tray = await super().get(entity_id=entity_id, context=context, options=options)
        return None if tray is None or tray.withdrawn else tray


class TraysByRead(Trays):
    """An override of `_get` does not find them."""

    async def _get(
        self, entity_id: int, context: NoUserCtx, options: Sequence[ExecutableOption] | None = None
    ) -> Tray | None:
        """Read no withdrawn tray."""
        tray = await super()._get(entity_id, context, options)
        return None if tray is None or tray.withdrawn else tray


class ShownInAll:
    """A mixin whose `_all` leaves out the rows with the hidden name."""

    async def _all(self, statement: Select[Any], context: NoUserCtx) -> list[Any]:
        """Narrow the statement."""
        model = self.model
        return await super()._all(statement.where(model.name != HIDDEN), context)


class TraysByAll(ShownInAll, Trays):
    """The statement of every read leaves them out."""


class TraysByAllAfterwards(Trays):
    """An override of `_all` leaves them out after its statement."""

    async def _all(self, statement: Select[Tray], context: NoUserCtx) -> list[Tray]:
        """Pass over what is withdrawn."""
        return [tray for tray in await super()._all(statement, context) if not tray.withdrawn]


class BareTraysByAll(ShownInAll, AutoCRUD[NoUserCtx, Tray, NewBox, BoxChange, int]):
    """The same in a class without options."""


def _statements(sent: Sequence[str]) -> list[str]:
    """Return the table of each statement that reads, and the verb and the table of each that writes."""
    found = []
    for statement in sent:
        verb = statement.split(maxsplit=1)[0]
        (table, *_) = re.findall(r"(?:FROM|UPDATE|INSERT INTO) kwik_test_options_(\w+)", statement)
        found.append(table if verb == "SELECT" else f"{verb} {table}")
    return found


async def _ids_of(session: KwikAsyncSession, *rows: Box | Tray) -> list[int]:
    """Add the rows, and return their ids; the session holds none of them."""
    session.add_all(rows)
    await session.flush()
    found = [row.id for row in rows]
    session.expunge_all()
    return found


async def _names(session: KwikAsyncSession) -> list[str]:
    """Return the names of the trays as the database has them."""
    return list(await session.scalars(select(Tray.name).order_by(Tray.id)))


def _loaded(held: object) -> set[str]:
    """Return the relationships that an object has loaded."""
    return set(inspect(held).mapper.relationships.keys()) - inspect(held).unloaded


async def _count(session: KwikAsyncSession, model: type[Base]) -> int:
    """Return how many rows of `model` there are, the hidden ones too."""
    return await session.scalar(select(func.count()).select_from(model)) or 0


@pytest.fixture
def context(session: KwikAsyncSession) -> NoUserCtx:
    """Return a context over the test's session, without a user."""
    return Context(session=session, user=None)


@pytest.fixture
async def crate_ids(session: KwikAsyncSession) -> dict[str, int]:
    """
    Return the ids of a shown and of a hidden crate, by their mark, which is their lining too.

    A hidden parcel of no kind and a hidden sack are there too; the session holds none of the four.
    """
    crates = {mark: Crate(mark=mark, lining=mark) for mark in (SHOWN, HIDDEN)}
    session.add_all([*crates.values(), Parcel(mark=HIDDEN), Sack(mark=HIDDEN)])
    await session.flush()
    found = {mark: crate.id for mark, crate in crates.items()}
    session.expunge_all()
    return found


@pytest.fixture
async def box_id(session: KwikAsyncSession) -> int:
    """Return the id of a box that has everything; the session holds none of it."""
    return await _a_box(session, SHOWN)


async def _a_box(session: KwikAsyncSession, name: str, items: Sequence[str] = ("a", "b")) -> int:
    """Add a box that has everything, and return its id; the session holds none of it."""
    box = Box(name=name, items=[Item(name=each) for each in items], slips=[Slip(name="a"), Slip(name="b")], lid=Lid())
    box.tags, box.stamps = [Tag(name="a"), Tag(name="b")], [Stamp(name="a"), Stamp(name="b")]
    box.room = Room()
    session.add(box)
    await session.flush()
    found = box.id
    session.expunge_all()
    return found


READ = ["box", "item"]
LISTED = ["box", "box", "slip"]
UPDATED = ["box", "box_tag", "UPDATE box", *READ]


class TestWhatIsLoaded:
    """Each call reads with the options that are for it."""

    @pytest.mark.parametrize(
        ("call", "given", "statements", "loaded"),
        [
            ("get", {}, READ, {"items"}),
            ("get_if_exist", {}, READ, {"items"}),
            ("create_if_not_exist", {"obj_in": NewBox(name=SHOWN), "filters": {"name": SHOWN}}, READ, {"items"}),
            ("create", {"obj_in": NewBox(name=NEW)}, ["INSERT box", *READ], {"items"}),
            ("create_from_values", {"values": {"name": NEW}}, ["INSERT box", *READ], {"items"}),
            ("update", {"obj_in": BoxChange(name=NEW)}, UPDATED, {"items"}),
            ("update_from_values", {"values": {"name": NEW}}, UPDATED, {"items"}),
            ("get_multi", {}, LISTED, {"slips"}),
            ("paginate", {}, LISTED, {"slips"}),
        ],
    )
    async def test_what_each_call_loads(  # noqa: PLR0913, PLR0917
        self,
        session: KwikAsyncSession,
        context: NoUserCtx,
        box_id: int,
        call: str,
        given: dict[str, Any],
        statements: list[str],
        loaded: set[str],
    ) -> None:
        """A row that comes back has what `select_options` name, and one of a list what `list_options` name."""
        by_id = {} if call.startswith(("create", "get_multi", "paginate")) else {"entity_id": box_id}
        of_a_list = (select(Box),) if call == "paginate" else ()

        with captured_statements(session) as sent:
            found = await getattr(BoxesWithOptions(), call)(*of_a_list, **by_id, **given, context=context)

        box = found[1][0] if isinstance(found, tuple) else found
        assert _statements(sent) == statements
        assert _loaded(box) == loaded

    async def test_a_deletion_loads_what_goes_with_the_row(
        self, session: KwikAsyncSession, context: NoUserCtx, box_id: int
    ) -> None:
        """It reads the row without the options, and SQLAlchemy reads the rest, as for a class without any."""
        other_id = await _a_box(session, SHOWN)

        with captured_statements(session) as sent:
            await BoxesWithOptions().delete(entity_id=box_id, context=context)
        with captured_statements(session) as plain:
            await Boxes().delete(entity_id=other_id, context=context)

        assert _statements(sent) == _statements(plain)
        assert _statements(sent)[:4] == ["box", "item", "lid", "slip"]
        assert await _count(session, Box) == 0

    async def test_lists_have_the_select_options_without_any_of_their_own(
        self, context: NoUserCtx, box_id: int
    ) -> None:
        """None says that a list has none of its own; an empty tuple is for a list that loads nothing."""

        class SameInLists(BoxesWithOptions):
            list_options = None

        class NothingInLists(BoxesWithOptions):
            list_options = ()

        _, (same,) = await SameInLists().get_multi(context=context)
        assert (same.id, _loaded(same)) == (box_id, {"items"})
        context.session.expunge_all()
        _, (bare,) = await NothingInLists().get_multi(context=context)
        assert _loaded(bare) == set()

    async def test_an_update_takes_a_row_that_the_session_holds_as_it_is(
        self, session: KwikAsyncSession, context: NoUserCtx, box_id: int
    ) -> None:
        """Without `update_options` nothing is read before the write, and the row is read again after it."""

        class NothingBefore(BoxesWithOptions):
            update_options = ()

        held = await session.get_one(Box, box_id)

        with captured_statements(session) as sent:
            updated = await NothingBefore().update(entity_id=box_id, obj_in=BoxChange(name=NEW), context=context)

        assert updated is held
        assert _statements(sent) == ["UPDATE box", *READ]

    async def test_a_login_loads_nothing(
        self, session: KwikAsyncSession, context: NoUserCtx, user_factory: UserFactory
    ) -> None:
        """`get_by_email` gives the user for the login, the link and the reset, and none of them shows a role."""

        class UsersWithRoles(CRUDUsers[User]):
            select_options = (selectinload(User.roles),)

        users = UsersWithRoles()
        email = (await user_factory(password=PASSWORD)).email
        session.expunge_all()

        with captured_statements(session) as sent:
            found = await users.get_by_email(email=email, context=context)
            signed_in = await users.authenticate(email=email, password=PASSWORD, context=context)
        reset = await users.reset_password(email=email, password=PASSWORD, context=context)

        assert len(sent) == len((found, signed_in))
        assert found is signed_in is reset
        assert "roles" in inspect(reset).unloaded


class TestOptionsOfACall:
    """A call may say itself what it loads."""

    @pytest.mark.parametrize("call", ["get", "get_if_exist", "delete"])
    @pytest.mark.parametrize("kind", [tuple, list, iter])
    async def test_options_of_a_call_replace_those_of_the_class(
        self, context: NoUserCtx, box_id: int, call: str, kind: Callable[..., Any]
    ) -> None:
        """Whatever gives them one after the other will do. A deletion loads more afterwards."""
        seen = kind([selectinload(Box.seen)])

        box = await getattr(BoxesWithOptions(), call)(entity_id=box_id, context=context, options=seen)

        assert "seen" in _loaded(box)
        assert ("items" in _loaded(box)) == (call == "delete")

    @pytest.mark.parametrize("call", ["get", "get_if_exist"])
    async def test_a_call_may_ask_for_nothing(
        self, session: KwikAsyncSession, context: NoUserCtx, box_id: int, call: str
    ) -> None:
        """Then a row that the session holds is taken as it is, without a statement."""
        crud = BoxesWithOptions()
        box = await getattr(crud, call)(entity_id=box_id, context=context, options=())
        assert _loaded(box) == set()

        with captured_statements(session) as sent:
            assert await getattr(crud, call)(entity_id=box_id, context=context, options=()) is box
        assert not sent

    @pytest.mark.parametrize("call", ["get", "get_if_exist", "delete"])
    async def test_an_option_without_its_tuple_is_refused(self, context: NoUserCtx, box_id: int, call: str) -> None:
        """The error says what to write, and not what is no iterable."""
        with pytest.raises(TypeError, match=r"in a tuple, also a single one: \(selectinload\(\.\.\.\),\)"):
            await getattr(Boxes(), call)(entity_id=box_id, context=context, options=selectinload(Box.items))

    @pytest.mark.parametrize("name", ["select_options", "list_options"])
    async def test_an_option_without_its_tuple_in_a_class_is_refused(self, context: NoUserCtx, name: str) -> None:
        """The same mistake in the class, at the first use of it."""
        crud = type("Forgotten", (Boxes,), {name: selectinload(Box.items)})()

        with pytest.raises(TypeError, match="in a tuple, also a single one"):
            await crud.get_multi(context=context)

    async def test_a_role_has_its_count_with_every_option(
        self, session: KwikAsyncSession, admin_context: UserCtx, role_factory: RoleFactory
    ) -> None:
        """`user_count` comes with the statement itself, and not with an option."""
        role_id = (await role_factory(name="bakers", permissions=["bread:bake"])).id
        session.expunge_all()

        plain = await crud_roles.get(entity_id=role_id, context=admin_context, options=())
        assert (plain.user_count, _loaded(plain)) == (0, set())

        loaded = await crud_roles.get(
            entity_id=role_id, context=admin_context, options=(selectinload(Role.permissions),)
        )
        assert [permission.name for permission in loaded.permissions] == ["bread:bake"]

    async def test_a_deleted_permission_has_what_the_call_names(
        self, session: KwikAsyncSession, admin_context: UserCtx, role_factory: RoleFactory
    ) -> None:
        """Its own `delete` takes it from the roles first, and hands the options on."""
        await role_factory(name="bakers", permissions=["bread:bake"])
        permission_id = await session.scalar(select(Permission.id).where(Permission.name == "bread:bake"))
        session.expunge_all()

        gone = await crud_permissions.delete(
            entity_id=permission_id, context=admin_context, options=(selectinload(Permission.roles),)
        )

        assert gone.roles == []


EACH_WRITE = pytest.mark.parametrize(
    ("call", "given"),
    [
        ("update", {"obj_in": BoxChange(name=NEW)}),
        ("update_from_values", {"values": {"name": NEW}}),
        ("delete", {}),
        ("delete", {"options": (undefer(Tray.name),)}),
    ],
    ids=["update", "update_from_values", "delete", "delete with options"],
)


class TestWhatHidesARowFromAWrite:
    """What keeps a row from `get` keeps it from a write, and nothing has to be written for that."""

    @pytest.mark.parametrize("is_held", [False, True], ids=["not held", "held"])
    @EACH_WRITE
    @pytest.mark.parametrize(
        "crud", [TraysByAll, BareTraysByAll, TraysByAllAfterwards, TraysByIfExist, TraysByGet, TraysByRead]
    )
    async def test_a_row_that_a_method_hides(  # noqa: PLR0913
        self,
        session: KwikAsyncSession,
        context: NoUserCtx,
        crud: type[Trays],
        call: str,
        given: dict[str, Any],
        *,
        is_held: bool,
    ) -> None:
        """By a narrower statement, or by what only the `select_options` load. The other row is written."""
        shown_id, hidden_id = await _ids_of(session, Tray(name=SHOWN), Tray(name=HIDDEN))
        held = [await session.get_one(Tray, each) for each in (shown_id, hidden_id)] if is_held else []

        with pytest.raises(EntityNotFoundError):
            await getattr(crud(), call)(entity_id=hidden_id, context=context, **given)
        with pytest.raises(EntityNotFoundError):
            await crud().get_if_exist(entity_id=hidden_id, context=context)
        assert await _names(session) == [SHOWN, HIDDEN]

        await getattr(crud(), call)(entity_id=shown_id, context=context, **given)
        assert await _names(session) == ([HIDDEN] if call == "delete" else [NEW, HIDDEN])
        del held

    @pytest.mark.parametrize("is_held", [False, True], ids=["not held", "held"])
    @EACH_WRITE
    async def test_a_row_that_an_inner_join_leaves_out(
        self, session: KwikAsyncSession, context: NoUserCtx, call: str, given: dict[str, Any], *, is_held: bool
    ) -> None:
        """It is left out of a write in a class with an override, and otherwise only where the join is loaded."""

        class InARoom(Boxes):
            select_options = (joinedload(Box.room, innerjoin=True),)

        class InARoomByGet(InARoom):
            async def get(self, **given: Any) -> Box | None:  # noqa: ANN401
                return await super().get(**given)

        given = {} if call == "delete" else given
        (box_id,) = await _ids_of(session, Box(name=SHOWN))
        held = await session.get_one(Box, box_id) if is_held else None

        assert await InARoom().get(entity_id=box_id, context=context) is None
        with pytest.raises(EntityNotFoundError):
            await getattr(InARoomByGet(), call)(entity_id=box_id, context=context, **given)
        assert (await session.scalars(select(Box.name))).all() == [SHOWN]

        # As the page says: nothing tells kwik that the option leaves rows out.
        with nullcontext() if call == "delete" else pytest.raises(NoResultFound):
            await getattr(InARoom(), call)(entity_id=box_id, context=context, **given)
        assert (await session.scalars(select(Box.name))).all() == ([] if call == "delete" else [NEW])
        del held

    @pytest.mark.parametrize("given", [{}, {"options": ()}], ids=["plain", "with options=()"])
    async def test_a_held_row_that_passes_is_returned_as_it_is(
        self, session: KwikAsyncSession, context: NoUserCtx, box_id: int, given: dict[str, Any]
    ) -> None:
        """A call that loads nothing asks `_all` for the row, and the object keeps its values and what it has loaded."""

        class ShownBoxesByAll(ShownInAll, Boxes):
            pass

        held = await session.get_one(Box, box_id, options=[selectinload(Box.items)])
        await session.execute(
            update(Box).where(Box.id == box_id).values(room_id=None), execution_options={"synchronize_session": False}
        )
        room_id = held.room_id

        with captured_statements(session) as sent:
            assert await ShownBoxesByAll().get(entity_id=box_id, context=context, **given) is held

        assert _statements(sent) == ["box"]
        assert (held.room_id, _loaded(held)) == (room_id, {"items"})


def _hiding(method: str, hides: Callable[[Any], bool], model: type[Base], option: ExecutableOption) -> Any:  # noqa: ANN401
    """Return an object for the rows of `model` whose `method`, `get` or `_all`, leaves out those that `hides` names."""

    class Rows(AutoCRUD[NoUserCtx, model, NewBox, BoxChange, int]):
        select_options = (option,)

    class ByGet(Rows):
        async def get(self, **given: Any) -> Any:  # noqa: ANN401
            row = await super().get(**given)
            return None if row is None or hides(row) else row

    class ByAll(Rows):
        async def _all(self, statement: Select[Any], context: NoUserCtx) -> list[Any]:
            return [row for row in await super()._all(statement, context) if not hides(row)]

    return {"get": ByGet, "_all": ByAll}[method]()


class TestWhatHidesAHeldRowWithAnUnsavedChange:
    """In a session that will not flush, a method goes by what the database has, and the change stays."""

    @pytest.mark.parametrize("where", ["no_autoflush", "before_flush"])
    @pytest.mark.parametrize("name", [NEW, HIDDEN], ids=["changed", "the same value again"])
    @pytest.mark.parametrize(
        ("call", "given"), [("get", {}), ("update_from_values", {"values": {"name": SHOWN}}), ("delete", {})]
    )
    @pytest.mark.parametrize("method", ["get", "_all"])
    @pytest.mark.parametrize(
        ("model", "option", "held_with", "hides"),
        [
            (Tray, with_expression(Tray.lent, Tray.name == HIDDEN), (), lambda tray: tray.lent),
            (
                Tray,
                with_expression(Tray.withdrawn, Tray.name == HIDDEN),
                (with_expression(Tray.withdrawn, false()),),
                lambda tray: tray.withdrawn,
            ),
            (
                Box,
                selectinload(Box.items),
                (selectinload(Box.items.and_(Item.name != HIDDEN)),),
                lambda box: HIDDEN in {item.name for item in box.items},
            ),
        ],
        ids=["an expression with a default", "an expression with another value", "a collection in part"],
    )
    async def test_it_is_not_found(  # noqa: PLR0913, PLR0917
        self,
        session: KwikAsyncSession,
        context: NoUserCtx,
        model: type[Tray | Box],
        option: ExecutableOption,
        held_with: tuple[ExecutableOption, ...],
        hides: Callable[[Any], bool],
        method: str,
        call: str,
        given: dict[str, Any],
        name: str,
        where: str,
    ) -> None:
        """Whatever the object had: the default, a value of another statement, or only some of the related rows."""
        row = Tray(name=HIDDEN) if model is Tray else Box(name=HIDDEN, items=[Item(name=SHOWN), Item(name=HIDDEN)])
        (row_id,) = await _ids_of(session, row)
        held = await session.get_one(model, row_id, options=held_with)
        crud = _hiding(method, hides, model, option)

        async def ask() -> None:
            with nullcontext() if call == "get" else pytest.raises(EntityNotFoundError):
                assert await getattr(crud, call)(entity_id=row_id, context=context, **given) is None

        if where == "before_flush":
            event.listen(session.sync_session, where, lambda *_: await_(ask()), once=True)
            held.name = name
        else:
            with session.no_autoflush:
                held.name = name
                await ask()
        await session.flush()

        assert held.name == name
        assert list(await session.scalars(select(model.name))) == [name]


_SOME_ITEMS = selectinload(Box.items.and_(Item.name == "a"))


class TestWhatAWriteNeedsBesides:
    """A class with an override gets the row of `select_options`, and then what the call itself asks for."""

    @pytest.mark.parametrize(
        ("of_the_class", "of_the_call", "seen", "found", "statements"),
        [
            (joinedload(Box.items), (selectinload(Box.items),), ["a", "b"], ["a", "b"], ["box", "box", "item"]),
            (_SOME_ITEMS, (selectinload(Box.items),), ["a"], ["a", "b"], [*READ, *READ]),
            (selectinload(Box.items), (_SOME_ITEMS,), ["a", "b"], ["a"], [*READ, *READ]),
            (_SOME_ITEMS, (_SOME_ITEMS,), ["a"], ["a"], READ),
            (_SOME_ITEMS, (_SOME_ITEMS, undefer(Box.name)), ["a"], ["a"], [*READ, *READ]),
            (_SOME_ITEMS, (), ["a"], ["a"], READ),
        ],
        ids=[
            "in another way",
            "narrowed by the class",
            "narrowed by the call",
            "the same",
            "the same and more",
            "nothing",
        ],
    )
    @pytest.mark.parametrize("is_held", [False, True], ids=["not held", "held"])
    async def test_a_relationship_that_both_name(  # noqa: PLR0913, PLR0917
        self,
        session: KwikAsyncSession,
        context: NoUserCtx,
        box_id: int,
        of_the_class: ExecutableOption,
        of_the_call: tuple[ExecutableOption, ...],
        seen: list[str],
        found: list[str],
        statements: list[str],
        *,
        is_held: bool,
    ) -> None:
        """The override sees what the class loads, as in `get`, and the write has what it has asked for."""
        by_get = []

        class ByGet(Boxes):
            select_options = (of_the_class,)
            update_options = of_the_call

            async def get(self, **given: Any) -> Box | None:  # noqa: ANN401
                box = await super().get(**given)
                by_get.extend(item.name for item in box.items)
                return box

        held = await session.get_one(Box, box_id) if is_held else None

        with captured_statements(session) as sent:
            row = await ByGet()._row_to_write(box_id, context, of_the_call)

        assert held in {None, row}
        assert (by_get, [item.name for item in row.items]) == (seen, found)
        assert _statements(sent) == statements
        updated = await ByGet().update_from_values(entity_id=box_id, values={"name": NEW}, context=context)
        assert updated.name == NEW
        await ByGet().delete(entity_id=box_id, context=context, options=(selectinload(Box.items),))
        assert await _count(session, Box) == 0

    async def test_a_criteria_of_the_update_options(self, context: NoUserCtx, box_id: int) -> None:
        """A row that it hides is not there for an update, as in a class without an override."""

        class ByGet(Boxes):
            update_options = (with_loader_criteria(Box, Box.name != SHOWN),)

            async def get(self, **given: Any) -> Box | None:  # noqa: ANN401
                return await super().get(**given)

        with pytest.raises(EntityNotFoundError):
            await ByGet().update_from_values(entity_id=box_id, values={"name": NEW}, context=context)
        assert (await ByGet().get_if_exist(entity_id=box_id, context=context)).name == SHOWN

    async def test_a_criteria_of_the_class_counts_for_it_too(
        self, session: KwikAsyncSession, context: NoUserCtx
    ) -> None:
        """What the write asks for itself is read without the rows that the class hides."""
        box_id = await _a_box(session, SHOWN, items=["a", HIDDEN])

        class ByGet(BoxesWithShownItems):
            async def get(self, **given: Any) -> Box | None:  # noqa: ANN401
                return await super().get(**given)

        row = await ByGet()._row_to_write(box_id, context, (selectinload(Box.items),))

        assert [item.name for item in row.items] == ["a"]

    async def test_a_new_object_of_an_override(self, context: NoUserCtx) -> None:
        """It has no row that could be read with the options, and the update adds it."""

        class Making(Boxes):
            update_options = (selectinload(Box.items),)

            async def get(self, **_: Any) -> Box | None:  # noqa: ANN401
                return Box(name=SHOWN)

        made = await Making().update_from_values(entity_id=MANY, values={"name": NEW}, context=context)

        assert (made.name, inspect(made).persistent) == (NEW, True)


async def _get_of_an_application(*_: object, options: object = None, **__: object) -> None:
    """Find nothing."""


class TestWhatIsKwiksOwn:
    """Kwik takes a shorter way only where nobody has replaced the method that it goes by."""

    def test_the_classes_of_kwik(self) -> None:
        """Each has its own methods and those of `AutoCRUD`, and so has an empty class below it."""
        for kind in (Boxes, CRUDUsers[User], CRUDRoles[Role], CRUDPermissions[Permission]):
            crud = _class("Empty", (kind,), {})()
            assert crud._is_kwiks_own("get", "get_if_exist", "_get", "_all", "update", "delete")
        assert crud_roles._is_kwiks_own("get_permissions_assigned_to")
        assert crud_permissions._is_kwiks_own("get_roles_assigned_to")

    @pytest.mark.parametrize("kind", [Boxes, CRUDUsers[User], CRUDRoles[Role]])
    @pytest.mark.parametrize("name", ["get", "_get"])
    def test_a_replaced_method(self, kind: Any, name: str, monkeypatch: pytest.MonkeyPatch) -> None:  # noqa: ANN401
        """In a class, in a mixin before it, on the object, as each kind of callable, and by one assigned later."""
        mixin, override = type("Mixin", (), {name: _get_of_an_application}), _get_of_an_application
        on_the_object, before = _class("Own", (kind,), {})(), _class("Own", (kind,), {})()
        setattr(on_the_object, name, override)
        replaced = [
            on_the_object,
            _class("Own", (mixin, kind), {})(),
            *(
                _class("Own", (kind,), {name: each})()
                for each in (override, staticmethod(override), partial(override), partialmethod(override))
            ),
        ]

        for crud in replaced:
            assert not crud._is_kwiks_own(name)
            assert not crud._is_kwiks_own("get_if_exist", name)
            assert crud._is_kwiks_own("get_if_exist")
        assert _class("Own", (kind, mixin), {})()._is_kwiks_own(name)
        assert before._is_kwiks_own(name)
        monkeypatch.setattr(AutoCRUD, name, override)
        # `CRUDRoles` has a `_get` of its own, which hides the other.
        assert before._is_kwiks_own(name) is (name in vars(getattr(kind, "__origin__", kind)))


class TestACriteria:
    """What `select_options` leave out is not there, for any call."""

    def test_it_is_there_once(self) -> None:
        """Also where the options of the call have it too."""
        mine, load = with_loader_criteria(Box, Box.name != NEW), selectinload(Box.items)
        boxes, items, slips = ShownBoxes.select_options

        assert ShownBoxes()._with_criteria(None) == (boxes, items, slips)
        assert ShownBoxes()._with_criteria([load, items]) == (load, items, boxes)
        assert ShownBoxes()._with_criteria(iter([mine])) == (mine, boxes, items)
        assert ShownBoxes()._options_of_lists() == (boxes, items)
        assert Boxes()._with_criteria(()) == ()

    @pytest.mark.parametrize("is_held", [True, False])
    @pytest.mark.parametrize(
        ("call", "given"),
        [
            ("get_if_exist", {}),
            ("get_if_exist", {"options": ()}),
            ("get_if_exist", {"options": (selectinload(Box.items),)}),
            ("update", {"obj_in": BoxChange(name=NEW)}),
            ("update_from_values", {"values": {"name": NEW}}),
            ("delete", {}),
            ("delete", {"options": (selectinload(Box.items),)}),
        ],
    )
    async def test_a_criteria_counts_in_every_call(
        self, session: KwikAsyncSession, context: NoUserCtx, call: str, given: dict[str, Any], *, is_held: bool
    ) -> None:
        """A row that it hides is not found, also when the session holds it, and nothing happens to it."""
        hidden_id = await _a_box(session, HIDDEN)
        held = await session.get(Box, hidden_id) if is_held else None

        with pytest.raises(EntityNotFoundError):
            await getattr(ShownBoxes(), call)(entity_id=hidden_id, context=context, **given)
        if call == "get_if_exist":
            assert await ShownBoxes().get(entity_id=hidden_id, context=context, **given) is None

        assert held is None or held.name == HIDDEN
        assert await session.scalar(select(Box.name).where(Box.id == hidden_id)) == HIDDEN

    @pytest.mark.parametrize("call", ["get", "get_multi"])
    async def test_a_related_row_that_is_held_keeps_what_it_has(
        self, session: KwikAsyncSession, context: NoUserCtx, call: str
    ) -> None:
        """Also what a criteria hides, until the row forgets it. As the page says."""

        class Desks(AutoCRUD[NoUserCtx, Desk, NewBox, BoxChange, int]):
            select_options = (
                selectinload(Desk.tickets).selectinload(Ticket.stubs),
                with_loader_criteria(Stub, Stub.mark != HIDDEN),
            )

        async def marks() -> list[str]:
            found = await getattr(Desks(), call)(**given, context=context)
            desk = found if call == "get" else found[1][0]
            return sorted(stub.mark for stub in desk.tickets[0].stubs)

        desk = Desk(name=SHOWN, tickets=[Ticket(mark=SHOWN, stubs=[Stub(mark=SHOWN), Stub(mark=HIDDEN)])])
        session.add(desk)
        await session.flush()
        given = {"entity_id": desk.id} if call == "get" else {}
        session.expunge_all()
        ticket = (await session.scalars(select(Ticket).options(selectinload(Ticket.stubs)))).one()

        assert await marks() == sorted([SHOWN, HIDDEN])
        session.expire(ticket, ["stubs"])
        assert await marks() == [SHOWN]

    async def test_a_held_row_is_asked_for_and_not_read_again(
        self, session: KwikAsyncSession, context: NoUserCtx, box_id: int
    ) -> None:
        """With no options of its own a call wants the object as it is, if the row is there."""
        held = await session.get_one(Box, box_id, options=[selectinload(Box.items)])
        await session.execute(
            update(Box).where(Box.id == box_id).values(name=PAST), execution_options={"synchronize_session": False}
        )

        with captured_statements(session) as sent:
            assert await ShownBoxes().get(entity_id=box_id, context=context, options=()) is held

        assert _statements(sent) == ["box"]
        assert held.name == SHOWN
        assert _loaded(held) == {"items"}

    async def test_a_list_and_its_total(self, session: KwikAsyncSession, context: NoUserCtx, box_id: int) -> None:
        """Also with `list_options` that do not have it."""
        await _a_box(session, HIDDEN)

        for total, rows in (
            await ShownBoxes().get_multi(context=context),
            await ShownBoxes().paginate(select(Box), context=context),
        ):
            assert (total, [row.id for row in rows]) == (len(rows), [box_id])
            assert _loaded(rows[0]) == set()

    async def test_a_criteria_of_the_lists_counts_there(
        self, session: KwikAsyncSession, context: NoUserCtx, box_id: int
    ) -> None:
        """The page and the total see it, and a read of the row does not."""

        class SomeInLists(Boxes):
            list_options = (with_loader_criteria(Box, Box.name != HIDDEN),)

        hidden_id = await _a_box(session, HIDDEN)

        total, rows = await SomeInLists().get_multi(context=context)
        assert (total, [row.id for row in rows]) == (len(rows), [box_id])
        assert (await SomeInLists().get_if_exist(entity_id=hidden_id, context=context)).name == HIDDEN

    async def test_a_hidden_user_does_not_sign_in(
        self, session: KwikAsyncSession, context: NoUserCtx, user_factory: UserFactory, settings: BaseKwikSettings
    ) -> None:
        """No login, no reset, and no second account with the email."""

        class ShownUsers(CRUDUsers[User]):
            select_options = (with_loader_criteria(User, User.surname != HIDDEN),)

        email = (await user_factory(surname=HIDDEN, password=PASSWORD)).email
        again = UserRegistration(name=NEW, surname=NEW, email=email, password=PASSWORD)

        with using(crud_users=ShownUsers()):
            assert await crud_users.get_by_email(email=email, context=context) is None
            with pytest.raises(AuthenticationFailedError):
                await crud_users.authenticate(email=email, password=PASSWORD, context=context)
            with pytest.raises(UserNotFoundError):
                await crud_users.reset_password(email=email, password=PASSWORD, context=context)
            with pytest.raises(DuplicatedEntityError):
                await crud_users.create(obj_in=again, context=context)
            with pytest.raises(DuplicatedEntityError):
                await self._seed_without_an_administrator(session, settings, email)
        assert await session.scalar(select(func.count()).select_from(User).where(User.email == email)) == 1

    @staticmethod
    async def _seed_without_an_administrator(session: KwikAsyncSession, settings: BaseKwikSettings, email: str) -> None:
        """Seed the first administrator with an email, in a database where nobody is one."""
        await session.execute(update(Role).values(name=func.concat("not ", Role.name)))
        await session.execute(update(Permission).values(name=func.concat("not ", Permission.name)))
        session.expire_all()
        await seed_admin_user(session, settings.model_copy(update={"FIRST_SUPERUSER": email}))

    async def test_a_grant_of_a_hidden_permission_is_still_refused(
        self,
        session: KwikAsyncSession,
        identity_aware_client: IdentityAwareTestClient,
        admin_user: User,
        role_factory: RoleFactory,
    ) -> None:
        """What kwik decides by the permissions of a role counts those that its list leaves out, and the other way."""

        class ShownPermissions(CRUDPermissions[Permission]):
            select_options = (with_loader_criteria(Permission, Permission.name != "bread:bake"),)
            list_options = ()

        class SomeInLists(CRUDRoles[Role]):
            list_options = (with_loader_criteria(Role, Role.name != "bakers"),)

        role_id = (await role_factory(name="bakers", permissions=["bread:bake"])).id
        permission_id = await session.scalar(select(Permission.id).where(Permission.name == "bread:bake"))
        rights = [Permissions.role_update, Permissions.user_update, Permissions.permission_delete]
        scenario = Scenario().with_role("helpers", permissions=rights).with_user(name="helper", roles=["helpers"])
        helper = (await scenario.build(session=session, admin_user=admin_user)).users["helper"]
        path, body = f"/api/v1/roles/{role_id}/users", {"user_id": helper.id}

        with using(crud_permissions=ShownPermissions()):
            granted = await identity_aware_client.post_as(helper, path, json=body)
        with using(crud_roles=SomeInLists()):
            taken = await identity_aware_client.delete_as(helper, f"/api/v1/permissions/{permission_id}")

        assert (granted.status_code, granted.json()["detail"]) == (
            HTTPStatus.FORBIDDEN,
            "The role grants permissions that you lack",
        )
        assert (taken.status_code, taken.json()["detail"]) == (
            HTTPStatus.FORBIDDEN,
            "Roles have the permission, and you lack it",
        )


async def _within(session: KwikAsyncSession, statement: Select[Any]) -> int:
    """Return how many rows `statement` gives inside of another one, which takes its options away."""
    return await session.scalar(select(func.count()).select_from(statement.subquery())) or 0


def _ids_within(session: KwikAsyncSession, crud: Crates) -> Any:  # noqa: ANN401 - what the session gives
    """Read the ids of the crates that `crud` lets pass inside of an ``in_()`` of a select of all parcels."""
    return session.scalars(select(Parcel.id).where(Parcel.id.in_(crud.filtered(select(Crate.id)))))


def _a_union(filtered: Callable[..., Any]) -> Any:  # noqa: ANN401 - a compound select
    """Return a union of the filtered ids with themselves."""
    return union(filtered(select(Crate.id)), filtered(select(Crate.id)))


# The statements with which an application may take the ids or the number of the crates that a list has.
TAKE_THE_IDS = {
    "the rows": lambda filtered: filtered(select(Crate)),
    "a column": lambda filtered: filtered(select(Crate.id)),
    "in_": lambda filtered: select(Parcel.id).where(Parcel.id.in_(filtered(select(Crate.id)))),
    "a subquery": lambda filtered: select(filtered(select(Crate.id)).subquery()),
    "a CTE": lambda filtered: select(filtered(select(Crate.id)).cte()),
    "a union": _a_union,
}
TAKE_THE_NUMBER = {
    "a count of the ids": lambda filtered: filtered(select(func.count(Crate.id))),
    "a count with a condition": lambda filtered: filtered(select(func.count()).select_from(Crate).where(Crate.id > 0)),
    "a count inside of another": lambda filtered: select(filtered(select(func.count(Crate.id))).scalar_subquery()),
}
CRITERIA = [CratesByClass, CratesByMixin, CratesByBase, CratesByVariable]


class TestFiltered:
    """A criteria goes with the statement of `filtered`, also into another one, which takes its options away."""

    @pytest.mark.parametrize("crud", CRITERIA)
    @pytest.mark.parametrize("take", TAKE_THE_IDS)
    async def test_filtered_keeps_hidden_rows_out(
        self, session: KwikAsyncSession, crate_ids: dict[str, int], crud: type[Crates], take: str
    ) -> None:
        """Whatever the statement takes of the model, and wherever it is."""
        statement = TAKE_THE_IDS[take](crud().filtered)

        found = (await session.scalars(statement)).all()

        assert [getattr(each, "id", each) for each in found] == [crate_ids[SHOWN]]

    @pytest.mark.parametrize("crud", CRITERIA)
    @pytest.mark.parametrize("take", TAKE_THE_NUMBER)
    async def test_filtered_counts_no_hidden_row(
        self, session: KwikAsyncSession, crate_ids: dict[str, int], crud: type[Crates], take: str
    ) -> None:
        """Also inside of another statement."""
        assert await session.scalar(TAKE_THE_NUMBER[take](crud().filtered)) == 1
        assert await _count(session, Crate) == len(crate_ids)

    async def test_a_lambda_has_the_variable_of_the_call(
        self, session: KwikAsyncSession, crate_ids: dict[str, int]
    ) -> None:
        """Not the one of an earlier call, although SQLAlchemy keeps what it has made of the lambda."""
        crud = CratesByVariable()

        assert (await _ids_within(session, crud)).all() == [crate_ids[SHOWN]]
        crud.left_out = SHOWN
        assert (await _ids_within(session, crud)).all() == [crate_ids[HIDDEN]]

    def test_filtered_lets_the_error_of_a_lambda_through(self) -> None:
        """A `TypeError` that a function of the application raises is not taken for a change of SQLAlchemy."""
        crud = CratesByRule()

        with pytest.raises(TypeError, match=r"^the rule of the application$"):
            crud.filtered(select(Crate.id))

    async def test_filtered_has_the_criteria_of_the_lists(
        self, session: KwikAsyncSession, crate_ids: dict[str, int]
    ) -> None:
        """Also one that ``select_options`` do not have."""
        assert (await _ids_within(session, CratesInLists())).all() == [crate_ids[SHOWN]]

    async def test_filtered_has_each_criteria_of_the_model(
        self, session: KwikAsyncSession, crate_ids: dict[str, int]
    ) -> None:
        """Not the first one alone."""
        session.add(Crate(mark=NEW, lining=SHOWN))
        await session.flush()

        assert (await _ids_within(session, CratesByTwo())).all() == [crate_ids[SHOWN]]

    async def test_a_criteria_with_a_subquery_of_the_class_itself(
        self, session: KwikAsyncSession, crate_ids: dict[str, int]
    ) -> None:
        """The criteria select from the class themselves, and hold all the same."""

        class Listed(Crates):
            select_options = (
                with_loader_criteria(Crate, lambda cls: cls.id.in_(select(Crate.id).where(Crate.lining != HIDDEN))),
            )

        assert (await session.scalars(Listed().filtered(select(Crate.id)))).all() == [crate_ids[SHOWN]]
        assert (await _ids_within(session, Listed())).all() == [crate_ids[SHOWN]]

    async def test_filtered_keeps_hidden_rows_out_of_a_join(self, session: KwikAsyncSession) -> None:
        """A model that the statement only reaches by a join is limited too."""
        await _a_box(session, SHOWN, items=[SHOWN])
        await _a_box(session, HIDDEN, items=[NEW])
        matching = ShownBoxes().filtered(select(Item.name).join(Box, Box.id == Item.box_id))

        assert (await session.scalars(select(Item.name).where(Item.name.in_(matching)))).all() == [SHOWN]

    async def test_an_outer_join_loses_the_rows_without_a_row_of_the_model(
        self, session: KwikAsyncSession, box_id: int
    ) -> None:
        """The condition is in ``WHERE``."""
        session.add(Slip(name=NEW))
        await session.flush()
        statement = select(Slip.box_id).outerjoin(Box, Box.id == Slip.box_id)

        found = (await session.scalars(select(ShownBoxes().filtered(statement).subquery()))).all()

        assert set(found) == {box_id}

    @pytest.mark.parametrize(
        ("crud", "statement", "rows"),
        [
            pytest.param(
                Items,
                select(Box).join(Item, Item.box_id == Box.id).options(joinedload(Box.items)).distinct(),
                1,
                id="the model only joined, joined collection, distinct",
            ),
            pytest.param(
                CratesByBase,
                select(Item.id).join(Crate, Crate.mark == Item.name),
                1,
                id="a class with two tables, joined",
            ),
            pytest.param(
                CratesByClass,
                select(Item.id).outerjoin(Crate, Crate.mark == Item.name),
                1,
                id="a class with two tables, outer-joined",
            ),
            pytest.param(ShownBoxes, select(text("name")).select_from(Box), 1, id="a text"),
            pytest.param(ShownBoxes, select(Box.__table__.c.id), 1, id="the table"),
            pytest.param(CratesByClass, select(with_polymorphic(Parcel, [Crate]).id), 1, id="with_polymorphic"),
            pytest.param(Sacks, select(Sack.id), 1, id="a class in the table of its base"),
            pytest.param(NamedParcels, select(NamedParcel.id), len(("crate", "sack")), id="a class of a subquery"),
        ],
    )
    async def test_filtered_takes_a_statement_that_selects_from_the_model(
        self, session: KwikAsyncSession, crud: type[AutoCRUD], statement: Select[Any], rows: int
    ) -> None:
        """Whatever else it has, and however the class is mapped."""
        for name in (SHOWN, HIDDEN):
            await _a_box(session, name, items=[name])
        session.add_all([Crate(mark=HIDDEN, lining=HIDDEN), Crate(mark=SHOWN, lining=SHOWN), Sack(mark=SHOWN)])
        await session.flush()

        assert await _within(session, crud().filtered(statement)) == rows

    async def test_filtered_takes_a_count_that_names_the_model_in_where_alone(
        self, session: KwikAsyncSession, box_id: int
    ) -> None:
        """It selects from the model all the same."""
        await _a_box(session, HIDDEN)
        statement = ShownBoxes().filtered(select(func.count()).where(Box.id >= box_id))

        assert await session.scalar(select(statement.scalar_subquery())) == 1

    @pytest.mark.parametrize(
        ("crud", "statement"),
        [
            pytest.param(CratesByClass, select(aliased(Crate).id), id="an alias"),
            pytest.param(NoCrates, select(aliased(Crate).id), id="an alias, with a condition that names no table"),
            pytest.param(CratesByClass, select(aliased(Crate, flat=True).id), id="an alias of each table"),
            pytest.param(
                CratesByClass, select(with_polymorphic(Parcel, [Crate], aliased=True).id), id="an alias of the kinds"
            ),
            pytest.param(
                CratesByClass, select(literal(1)).where(select(Crate.id).exists()), id="the model in a subquery alone"
            ),
            pytest.param(CratesByClass, select(Parcel.id), id="its base class"),
        ],
    )
    def test_filtered_refuses_an_alias(self, crud: type[Crates], statement: Select[Any]) -> None:
        """And whatever else does not select from the model itself: its criteria would not count there."""
        message = (
            f"{crud.__name__}.filtered needs a statement that selects from Crate itself, and this one has it only "
            "behind an alias or in a subquery, or not at all: select from Crate itself, or, without filtered, "
            "write the condition for the alias into where"
        )

        with pytest.raises(TypeError, match=f"^{re.escape(message)}$"):
            crud().filtered(statement)

    def test_filtered_refuses_a_union(self) -> None:
        """It has no ``WHERE`` for the condition."""
        message = (
            "CratesByClass.filtered needs a select, and not for example a union: give it each select of the union, and "
            "make the union of what it returns"
        )

        with pytest.raises(TypeError, match=f"^{re.escape(message)}$"):
            CratesByClass().filtered(union(select(Crate.id), select(Crate.id)))

    @pytest.mark.parametrize(
        "statement",
        [
            pytest.param(select(Crate.__table__.c.id), id="one table of two"),
            pytest.param(select(func.count()).where(Crate.id > 0), id="a count of one table of two"),
        ],
    )
    def test_filtered_refuses_a_statement_without_the_table_of_a_condition(self, statement: Select[Any]) -> None:
        """The condition would join that table crosswise."""
        message = (
            f"CratesByBase.filtered has a criteria on the table {Parcel.__tablename__}, which the statement does not "  # noqa: S608 - a message, no SQL
            "select from, as that of a base class of Crate: select from Crate itself, as with select_from(Crate)"
        )

        with pytest.raises(TypeError, match=f"^{re.escape(message)}$"):
            CratesByBase().filtered(statement)
        CratesByBase().filtered(statement.select_from(Crate))

    @pytest.mark.parametrize(
        ("crud", "column"),
        [(CratesByBase, Crate.id), (CratesByClass, Crate.mark)],
        ids=["a condition on the base class", "a column of the base class"],
    )
    async def test_inside_of_a_statement_on_the_same_class(
        self,
        session: KwikAsyncSession,
        crate_ids: dict[str, int],
        crud: type[Crates],
        column: InstrumentedAttribute[Any],
    ) -> None:
        """With both tables in use SQLAlchemy refuses it, until the statement says that it takes nothing from there."""
        inside, outside = select(column), select(Crate.id)

        with pytest.raises(InvalidRequestError, match="due to auto-correlation"):
            await session.scalars(outside.where(column.in_(crud().filtered(inside))))
        found = await session.scalars(outside.where(column.in_(crud().filtered(inside.correlate(None)))))
        assert found.all() == [crate_ids[SHOWN]]

    def test_filtered_keeps_a_statement_apart_that_says_so(self) -> None:
        """Whoever has said that the statement takes nothing from the one around it is still heard."""
        matching = CratesByClass().filtered(select(Crate.id).where(Item.id == Crate.id).correlate(None))

        sent = str(select(Item.id).where(matching.exists()))

        assert f", {Item.__tablename__} \nWHERE" in sent

    @pytest.mark.parametrize("crud", [CratesByClass, CratesByBase])
    def test_filtered_keeps_the_correlations_of_the_statement(self, crud: type[Crates]) -> None:
        """A statement that takes the model from the one around it still does, and both of its tables."""
        matching = crud().filtered(select(Item.name).select_from(Crate).where(Item.id == Crate.id))

        sent = str(select(Crate.id).where(matching.exists()))

        assert f"FROM {Item.__tablename__} \nWHERE" in sent

    async def test_filtered_lets_an_alias_pass_beside_the_model(
        self, session: KwikAsyncSession, crate_ids: dict[str, int]
    ) -> None:
        """The rows that are selected from the model itself are limited."""
        other = aliased(Crate)
        statement = select(Crate.id.label("own"), other.id.label("other")).where(other.id == Crate.id)

        assert await _within(session, CratesByClass().filtered(statement)) == 1
        assert await _within(session, statement) == len(crate_ids)

    @pytest.mark.parametrize("crud", [Boxes, BoxesWithOptions])
    def test_a_class_without_a_criteria_takes_every_statement(self, crud: type[Boxes]) -> None:
        """It gives back the very statement when there is nothing to search or filter."""
        for statement in (select(aliased(Box).id), union(select(Box.id), select(Box.id))):
            assert crud().filtered(statement) is statement

    def test_a_criteria_on_another_class_refuses_no_statement(self) -> None:
        """Nor does it here: the crates are only some of the parcels."""
        for statement in (select(aliased(Parcel).id), union(select(Parcel.id), select(Parcel.id))):
            Parcels().filtered(statement)

    async def test_a_criteria_on_a_subclass_does_not_join_its_table(
        self, session: KwikAsyncSession, crate_ids: dict[str, int]
    ) -> None:
        """It would join the two tables crosswise: it stays an option, for the rows of the subclass."""
        matching = Parcels().filtered(select(Parcel.id))

        assert Crate.__tablename__ not in str(select(matching.subquery()))
        assert await _within(session, matching) == await _count(session, Parcel)
        assert await _count(session, Parcel) > len(crate_ids)

    @pytest.mark.parametrize("crud", [ShownBoxes, BoxesWithShownItems])
    async def test_a_criteria_on_another_class_counts_at_the_top_only(
        self, session: KwikAsyncSession, crud: type[Boxes]
    ) -> None:
        """There SQLAlchemy applies it, and inside of another statement nothing does."""
        await _a_box(session, SHOWN, items=[SHOWN, HIDDEN])
        matching = crud().filtered(select(Item.name).join(Box, Box.id == Item.box_id))

        assert (await session.scalars(matching)).all() == [SHOWN]
        assert await _within(session, matching) == len((SHOWN, HIDDEN))


# What a crate also is, each with a mark.
BEYOND_THE_CLASS = {"a mixin": Marked, "a base without a table": Kept, "a base with a table of its own": Parcel}


def _crates_limited_by(limited: type, attribute: str = "select_options", *, include_aliases: bool) -> type[Crates]:
    """Return a class for crates whose `attribute` leaves out what is hidden by a criteria for `limited`."""
    criteria = with_loader_criteria(limited, lambda cls: cls.mark != HIDDEN, include_aliases=include_aliases)
    return type("Limited", (Crates,), {attribute: (criteria,)})


def _the_refusal(crud: str, attribute: str, limited: type, model: type) -> str:
    """Return the pattern of the error for a criteria that SQLAlchemy would leave out."""
    written = f"with_loader_criteria({limited.__name__}, ..."
    applied_to = f"{model.__name__} only" if issubclass(model, limited) else "related rows only in a join or"
    message = (
        f"{crud}.{attribute} has a {written}), which SQLAlchemy applies to {applied_to} with include_aliases=True: "
        f"write {written}, include_aliases=True), or, if it is for the rows of a relationship alone, "
        f"selectinload({model.__name__}.<relationship>.and_(...))"
    )
    return f"^{re.escape(message)}$"


class TestACriteriaBeyondTheClass:
    """One for a mixin or a base class of the model, which SQLAlchemy applies only with ``include_aliases=True``."""

    @pytest.mark.parametrize("attribute", ["select_options", "list_options", "update_options"])
    @pytest.mark.parametrize("limited", BEYOND_THE_CLASS.values(), ids=BEYOND_THE_CLASS)
    def test_without_include_aliases_it_is_refused(self, limited: type, attribute: str) -> None:
        """When the object is made: every call would show and change what it is meant to hide."""
        crud = _crates_limited_by(limited, attribute, include_aliases=False)

        with pytest.raises(ValueError, match=_the_refusal("Limited", attribute, limited, Crate)):
            crud()

    @pytest.mark.parametrize("limited", BEYOND_THE_CLASS.values(), ids=BEYOND_THE_CLASS)
    async def test_with_include_aliases_it_limits_every_call(
        self, session: KwikAsyncSession, context: NoUserCtx, crate_ids: dict[str, int], limited: type
    ) -> None:
        """The hidden row is not found, not listed, and nothing happens to it."""
        crud, hidden = _crates_limited_by(limited, include_aliases=True)(), crate_ids[HIDDEN]

        assert await crud.get(entity_id=hidden, context=context) is None
        for total, rows in (
            await crud.get_multi(context=context),
            await crud.paginate(select(Crate), context=context),
        ):
            assert (total, [row.id for row in rows]) == (len(rows), [crate_ids[SHOWN]])
        with pytest.raises(EntityNotFoundError):
            await crud.update_from_values(entity_id=hidden, values={"lining": NEW}, context=context)
        with pytest.raises(EntityNotFoundError):
            await crud.delete(entity_id=hidden, context=context)
        assert (await _ids_within(session, crud)).all() == [crate_ids[SHOWN]]
        assert await session.scalar(select(Crate.lining).where(Crate.id == hidden)) == HIDDEN

    def test_a_criteria_for_the_class_itself_needs_none(self) -> None:
        """SQLAlchemy applies it as it is."""
        _crates_limited_by(Crate, include_aliases=False)()

    @pytest.mark.parametrize("attribute", ["select_options", "list_options", "update_options"])
    @pytest.mark.parametrize("limited", [Marked, Kept], ids=["a mixin", "a base without a table"])
    def test_a_class_without_a_table_that_the_model_does_not_have(self, limited: type, attribute: str) -> None:
        """SQLAlchemy applies such a criteria where a join loads the related rows, and not with a `selectinload`."""
        criteria = with_loader_criteria(limited, lambda cls: cls.mark != HIDDEN)
        crud = type("Limited", (Desks,), {attribute: (selectinload(Desk.tickets), criteria)})

        with pytest.raises(ValueError, match=_the_refusal("Limited", attribute, limited, Desk)):
            crud()
        criteria = with_loader_criteria(limited, lambda cls: cls.mark != HIDDEN, include_aliases=True)
        type("Limited", (Desks,), {attribute: (criteria,)})()

    def test_a_criteria_on_another_class_needs_none(self) -> None:
        """Nor does one for a class with a table from which that of a related row is derived, as the page says."""
        criteria = with_loader_criteria(Parcel, Parcel.mark != HIDDEN)

        type("Marks", (Vans,), dict.fromkeys(("select_options", "list_options", "update_options"), (criteria,)))()

    @pytest.mark.parametrize(
        ("kwiks", "columns", "model", "limit"),
        [
            pytest.param(CRUDUsers, UserColumns, User, lambda cls: cls.surname != HIDDEN, id="users"),
            pytest.param(CRUDRoles, RoleColumns, Role, lambda cls: cls.name != HIDDEN, id="roles"),
            pytest.param(CRUDPermissions, PermissionColumns, Permission, lambda cls: cls.name != HIDDEN, id="rights"),
        ],
    )
    def test_the_classes_of_kwik(
        self, kwiks: type[AutoCRUD], columns: type, model: type, limit: Callable[[type], Any]
    ) -> None:
        """For their columns alone it has to say so, and for the class of the application not."""

        def made(limited: type, **given: bool) -> AutoCRUD:
            options = (with_loader_criteria(limited, limit, **given),)
            return type("Limited", (kwiks,), {"select_options": options})()

        with pytest.raises(ValueError, match=_the_refusal("Limited", "select_options", columns, model)):
            made(columns)
        made(columns, include_aliases=True)
        made(model)

    async def test_a_property_is_looked_at_in_the_calls(self, context: NoUserCtx, box_id: int) -> None:
        """What it returns may need a request, so it is not read when the object is made."""
        of_the_request: list[type] = []

        class ByRequest(Crates):
            @property
            def select_options(self) -> tuple[ExecutableOption, ...]:
                return (with_loader_criteria(of_the_request[0], lambda cls: cls.mark != HIDDEN),)

        crud = ByRequest()
        of_the_request.append(Marked)
        refusal = _the_refusal("ByRequest", "select_options", Marked, Crate)
        calls = (
            partial(crud.get, entity_id=box_id, context=context),
            partial(crud.get_multi, context=context),
            partial(crud.delete, entity_id=box_id, context=context),
            partial(crud.create_if_not_exist, obj_in=NewBox(name=NEW), context=context, filters={"mark": NEW}),
        )

        with pytest.raises(ValueError, match=refusal):
            crud.filtered(select(Crate.id))
        for call in calls:
            with pytest.raises(ValueError, match=refusal):
                await call()

    async def test_options_that_an_init_sets_for_lists_are_looked_at_in_the_calls(self, context: NoUserCtx) -> None:
        """They were not there when the class was looked at."""

        class SetLater(Crates):
            def __init__(self) -> None:
                super().__init__()
                self.list_options = (with_loader_criteria(Marked, lambda cls: cls.mark != HIDDEN),)

        with pytest.raises(ValueError, match=_the_refusal("SetLater", "list_options", Marked, Crate)):
            await SetLater().get_multi(context=context)

    async def test_update_options_that_are_a_property_are_looked_at_in_the_calls(
        self, context: NoUserCtx, box_id: int
    ) -> None:
        """Before the row is read."""

        class ByRequest(Boxes):
            @property
            def update_options(self) -> tuple[ExecutableOption, ...]:
                return (with_loader_criteria(Marked, lambda cls: cls.mark != HIDDEN),)

        refused = pytest.raises(ValueError, match=_the_refusal("ByRequest", "update_options", Marked, Box))
        with captured_statements(context.session) as sent:
            with refused:
                await ByRequest().update(entity_id=box_id, obj_in=BoxChange(name=NEW), context=context)
            with refused:
                await ByRequest().update_from_values(entity_id=box_id, values={"name": NEW}, context=context)
        assert sent == []

    async def test_a_sign_in_looks_at_a_property_too(self, context: NoUserCtx) -> None:
        """`get_by_email` reads the criteria by itself."""

        class ByRequest(CRUDUsers[User]):
            @property
            def select_options(self) -> tuple[ExecutableOption, ...]:
                return (with_loader_criteria(UserColumns, lambda cls: cls.surname != HIDDEN),)

        with pytest.raises(ValueError, match=_the_refusal("ByRequest", "select_options", UserColumns, User)):
            await ByRequest().get_by_email(email="somebody@example.com", context=context)


WHOLE = [selectinload(getattr(Box, name)) for name in RELATIONSHIPS]
IN_PART = [
    selectinload(Box.room),
    selectinload(Box.items.and_(Item.name == "a")),
    selectinload(Box.slips.and_(Slip.name == "a")),
    selectinload(Box.lid.and_(Lid.id < 0)),
    selectinload(Box.tags.and_(Tag.name == "a")),
    selectinload(Box.seen.and_(Item.name == "a")),
    selectinload(Box.stamps.and_(Stamp.name == "a")),
]
HELD = pytest.mark.parametrize("options", [None, [], WHOLE, IN_PART], ids=["not at all", "bare", "whole", "in part"])


class TestADeletion:
    """What a deletion does with the rows behind the relationships of the row."""

    @HELD
    async def test_a_deleted_row_takes_all_of_a_collection_along(
        self, session: KwikAsyncSession, context: NoUserCtx, box_id: int, options: list[ExecutableOption] | None
    ) -> None:
        """However much of it the session holds, and what was loaded can still be read."""
        held = None if options is None else await session.get_one(Box, box_id, options=options)
        before = set() if held is None else _loaded(held)
        seen = [item.name for item in held.seen] if "seen" in before else None

        gone = await Boxes().delete(entity_id=box_id, context=context)

        assert held is None or gone is held
        assert [await _count(session, model) for model in (Box, Item, Lid, Stamp)] == [0, 0, 0, 0]
        assert await session.scalar(select(func.count()).select_from(_tags_of_boxes)) == 0
        assert sorted(await session.scalars(select(Tag.name))) == ["a", "b"]
        assert (await session.execute(select(Slip.name, Slip.box_id).order_by(Slip.name))).all() == [
            ("a", None),
            ("b", None),
        ]
        assert gone.name == SHOWN
        assert before <= _loaded(gone)
        assert seen is None or [item.name for item in gone.seen] == seen

    async def test_what_was_changed_in_a_collection_counts(
        self, session: KwikAsyncSession, context: NoUserCtx, box_id: int
    ) -> None:
        """An item that was added goes too, also with autoflush off, and a slip that was taken out stays."""
        box = await session.get_one(Box, box_id, options=[selectinload(Box.items), selectinload(Box.slips)])
        added, (taken, _) = Item(name=NEW), box.slips

        with session.no_autoflush:
            box.items.append(added)
            box.slips.append(Slip(name=NEW))
            box.slips.remove(taken)
            gone = await Boxes().delete(entity_id=box_id, context=context)

        assert gone.items[-1] is added
        assert await _count(session, Item) == 0
        assert (await session.scalars(select(Slip.box_id))).all() == [None] * len(["a", "b", NEW])

    async def test_a_row_that_was_replaced_past_the_session(
        self, session: KwikAsyncSession, context: NoUserCtx, box_id: int
    ) -> None:
        """The lid that is there now goes with the box, and not the one that the session knows."""
        box = await session.get_one(Box, box_id, options=[selectinload(Box.lid)])
        lids = Lid.__table__
        await session.execute(lids.delete().where(lids.c.id == box.lid.id))
        await session.execute(lids.insert().values(box_id=box_id))

        await Boxes().delete(entity_id=box_id, context=context)

        assert await _count(session, Lid) == 0

    async def test_a_change_of_the_row_is_not_written_for_it(
        self, session: KwikAsyncSession, context: NoUserCtx, box_id: int
    ) -> None:
        """With autoflush off nothing is, as SQLAlchemy does it, and the object keeps the change."""
        box = await session.get_one(Box, box_id, options=[selectinload(Box.items)])

        with session.no_autoflush, captured_statements(session) as sent:
            box.name = UNSAVED
            await Boxes().delete(entity_id=box_id, context=context)

        assert "UPDATE box" not in _statements(sent)
        assert box.name == UNSAVED

    async def test_what_the_database_deletes_is_not_read(
        self, session: KwikAsyncSession, context: NoUserCtx, box_id: int
    ) -> None:
        """A relationship with `passive_deletes` stays as the session has it."""
        held = await session.get_one(Box, box_id, options=[selectinload(Box.stamps)])

        with captured_statements(session) as sent:
            assert await Boxes().delete(entity_id=box_id, context=context) is held

        assert "stamp" not in _statements(sent)
        assert "stamps" in _loaded(held)
        assert await _count(session, Stamp) == 0

    @pytest.mark.parametrize("is_held", [False, True], ids=["not held", "held in part"])
    @pytest.mark.parametrize("part", [_SOME_ITEMS, selectinload(Box.items)], ids=["narrowed", "whole"])
    async def test_what_goes_along_does_not_hang_on_the_options(
        self, session: KwikAsyncSession, context: NoUserCtx, box_id: int, part: ExecutableOption, *, is_held: bool
    ) -> None:
        """The deletion reads the items itself, and the object has those that the options have loaded, for an answer."""
        held = await session.get_one(Box, box_id, options=IN_PART) if is_held else None
        options = (part, selectinload(Box.slips.and_(Slip.name == "b")), selectinload(Box.lid.and_(Lid.id < 0)))

        with captured_statements(session) as sent:
            gone = await Boxes().delete(entity_id=box_id, context=context, options=options)

        assert held in {None, gone}
        assert [item.name for item in gone.items] == (["a"] if part is _SOME_ITEMS else ["a", "b"])
        assert ([slip.name for slip in gone.slips], gone.lid) == (["b"], None)
        reads = [table for table in _statements(sent) if table in {"item", "lid", "slip"}]
        assert sorted(reads) == ["item", "item", "lid", "lid", "slip", "slip"]
        assert [await _count(session, model) for model in (Box, Item, Lid)] == [0, 0, 0]
        assert (await session.scalars(select(Slip.box_id))).all() == [None, None]

    async def test_the_old_rows_are_let_go_when_nobody_asks_for_them(
        self, session: KwikAsyncSession, context: NoUserCtx
    ) -> None:
        """They are read again then, with a photo that somebody else has added to one of them."""
        album = Album(leaves=[Leaf(photos=[Photo(mark="a")])])
        session.add(album)
        await session.flush()
        album_id, leaf_id = album.id, album.leaves[0].id
        session.expunge_all()
        held = await session.get_one(Album, album_id, options=[selectinload(Album.leaves)])
        await session.execute(Photo.__table__.insert().values(leaf_id=leaf_id, mark="b"))

        assert await Albums().delete(entity_id=album_id, context=context) is held

        assert await _count(session, Photo) == 0

    async def test_a_statement_of_the_application_sees_every_row(
        self, session: KwikAsyncSession, context: NoUserCtx, box_id: int
    ) -> None:
        """One of a listener that runs in the flush of the deletion is none that loads a relationship."""

        class SomeBoxes(Boxes):
            select_options = (with_loader_criteria(Tag, Tag.name != "b"),)

        seen = []

        def note(flushing: Session, *_: object) -> None:
            seen.extend(flushing.scalars(select(Tag.name).order_by(Tag.name)))

        event.listen(session.sync_session, "before_flush", note)
        with pytest.raises(IntegrityError):  # the tag that is hidden
            await SomeBoxes().delete(entity_id=box_id, context=context)

        assert seen == ["a", "b"]

    async def test_an_object_of_no_session(self, session: KwikAsyncSession, context: NoUserCtx, box_id: int) -> None:
        """An override may give one, as from a cache, which the deletion takes in."""

        class Detached(Boxes):
            async def get(self, **given: Any) -> Box | None:  # noqa: ANN401
                box = await super().get(**given)
                context.session.expunge(box)
                return box

        held = await session.get_one(Box, box_id, options=[selectinload(Box.items)])

        assert await Detached().delete(entity_id=box_id, context=context) is held

        assert [await _count(session, model) for model in (Box, Item)] == [0, 0]

    @HELD
    @pytest.mark.parametrize("given", [{}, {"options": (selectinload(Box.slips),)}], ids=["plain", "with options"])
    async def test_a_hidden_child_stops_the_deletion(
        self,
        session: KwikAsyncSession,
        context: NoUserCtx,
        options: list[ExecutableOption] | None,
        given: dict[str, Any],
    ) -> None:
        """It is not deleted unseen, whatever the session holds, so the database refuses, and nothing is gone."""
        box_id = await _a_box(session, SHOWN, items=["a", HIDDEN])
        held = None if options is None else await session.get_one(Box, box_id, options=options)

        with pytest.raises(IntegrityError):
            async with session.begin_nested():
                await ShownBoxes().delete(entity_id=box_id, context=context, **given)

        assert held is None or held in session
        assert await _count(session, Box) == 1
        assert sorted(await session.scalars(select(Item.name))) == ["a", HIDDEN]
        assert not session.sync_session.dispatch.do_orm_execute

    @pytest.mark.parametrize("options", [None, [], [selectinload(Jar.label)]], ids=["not at all", "bare", "whole"])
    @pytest.mark.parametrize("name", [SHOWN, HIDDEN])
    async def test_a_row_to_which_the_row_refers(
        self, session: KwikAsyncSession, context: NoUserCtx, name: str, options: list[ExecutableOption] | None
    ) -> None:
        """It goes along when the cascade says so. One that is hidden stays, and the database lets the jar go."""

        class Jars(AutoCRUD[NoUserCtx, Jar, NewBox, BoxChange, int]):
            select_options = (with_loader_criteria(JarLabel, JarLabel.name != HIDDEN),)

        jar = Jar(name=NEW, label=JarLabel(name=name))
        session.add(jar)
        await session.flush()
        jar_id = jar.id
        session.expunge_all()
        held = None if options is None else await session.get_one(Jar, jar_id, options=options)

        gone = await Jars().delete(entity_id=jar_id, context=context)

        assert held is None or gone is held
        assert await _count(session, Jar) == 0
        assert (await session.scalars(select(JarLabel.name))).all() == ([HIDDEN] if name == HIDDEN else [])

    async def test_a_criteria_that_is_for_statements_alone(
        self, session: KwikAsyncSession, context: NoUserCtx, box_id: int
    ) -> None:
        """One with ``propagate_to_loaders=False`` says that the relationships do not go by it."""

        class SomeBoxes(Boxes):
            select_options = (with_loader_criteria(Item, Item.name != "a", propagate_to_loaders=False),)

        held = await session.get_one(Box, box_id)

        assert await SomeBoxes().delete(entity_id=box_id, context=context) is held
        assert await _count(session, Item) == 0


class Desks(AutoCRUD[NoUserCtx, Desk, NewBox, BoxChange, int]):
    """The desks, two of which cannot have the same name."""

    refuse_duplicates = True


class Albums(AutoCRUD[NoUserCtx, Album, NewBox, BoxChange, int]):
    """The albums."""


class BoxesByAnOverride(Boxes):
    """The boxes, read with a statement of the application's own, which hands no options on."""

    update_options = (selectinload(Box.items),)

    async def get_if_exist(
        self,
        *,
        entity_id: int,
        context: NoUserCtx,
        options: Sequence[ExecutableOption] | None = None,  # noqa: ARG002 - that is the point
    ) -> Box:
        """Read the box."""
        return (await context.session.scalars(select(Box).where(Box.id == entity_id))).one()


async def _items(session: KwikAsyncSession) -> list[str]:
    """Return the names of the items that there are, in every box."""
    return list(await session.scalars(select(Item.name).order_by(Item.id)))


class TestAReplacedCollection:
    """What an update does with the rows behind a relationship that it sets."""

    @pytest.mark.parametrize("by", ["update", "update_from_values"])
    @pytest.mark.parametrize(
        ("options", "crud"),
        [
            pytest.param(None, Boxes, id="not held"),
            pytest.param([], Boxes, id="not loaded"),
            pytest.param(IN_PART, Boxes, id="in part"),
            pytest.param(WHOLE, Boxes, id="whole"),
            pytest.param(
                IN_PART, type("Named", (Boxes,), {"update_options": (selectinload(Box.items),)}), id="in update_options"
            ),
            pytest.param(
                [selectinload(Box.items), with_loader_criteria(Item, Item.name != "a")], Boxes, id="by a criteria"
            ),
            pytest.param(IN_PART, BoxesByAnOverride, id="by an override"),
        ],
    )
    async def test_a_replaced_collection_has_only_the_new_rows(  # noqa: PLR0913, PLR0917
        self,
        session: KwikAsyncSession,
        context: NoUserCtx,
        box_id: int,
        options: list[ExecutableOption] | None,
        crud: type[Boxes],
        by: str,
    ) -> None:
        """Whatever the session holds of it, and whoever has read that."""
        held = None if options is None else await session.get_one(Box, box_id, options=options)
        new = [Item(name=NEW)]
        given = {"obj_in": BoxItems(items=new)} if by == "update" else {"values": {"items": new}}

        updated = await getattr(crud(), by)(entity_id=box_id, context=context, **given)

        assert held is None or updated is held
        assert await _items(session) == [NEW]

    @pytest.mark.parametrize("options", [[], IN_PART], ids=["not loaded", "in part"])
    @pytest.mark.parametrize(
        ("name", "value", "rows", "left"),
        [
            ("items", list, select(Item.name), []),
            ("things", lambda: [Item(name=NEW)], select(Item.name), [NEW]),
            ("slips", lambda: [Slip(name=NEW)], select(Slip.name).where(Slip.box_id.is_not(None)), [NEW]),
            ("slips", list, select(Slip.name).where(Slip.box_id.is_(None)), ["a", "b"]),
            ("tags", lambda: [Tag(name=NEW)], select(Tag.name).join(_tags_of_boxes), [NEW]),
            ("tags", list, select(Tag.name).outerjoin(_tags_of_boxes).where(_IN_NO_BOX), ["a", "b"]),
            ("tag_names", lambda: [NEW], select(Tag.name).join(_tags_of_boxes), [NEW]),
            ("lid", Lid, select(func.count(Lid.id)), [1]),
            ("lid", lambda: None, select(Lid.id), []),
        ],
    )
    async def test_each_kind_of_relationship(  # noqa: PLR0913, PLR0917
        self,
        session: KwikAsyncSession,
        context: NoUserCtx,
        box_id: int,
        options: list[ExecutableOption],
        name: str,
        value: Callable[[], object],
        rows: Select[Any],
        left: list[object],
    ) -> None:
        """All the old rows go, or only refer to the box no longer, as the mapping says. A second name counts too."""
        held = await session.get_one(Box, box_id, options=options)

        assert await Boxes().update_from_values(entity_id=box_id, values={name: value()}, context=context) is held

        assert sorted(await session.scalars(rows)) == left

    async def test_the_object_of_a_unique_foreign_key_takes_two_steps(
        self, session: KwikAsyncSession, context: NoUserCtx
    ) -> None:
        """SQLAlchemy writes the new one before it deletes the old one. As the page says, None comes first."""
        (tray_id,) = await _ids_of(session, Tray(name=SHOWN, inlay=Inlay()))
        old_id = await session.scalar(select(Inlay.id))

        with pytest.raises(IntegrityError):
            async with session.begin_nested():
                await Trays().update_from_values(entity_id=tray_id, values={"inlay": Inlay()}, context=context)
        for inlay in (None, Inlay()):
            await Trays().update_from_values(entity_id=tray_id, values={"inlay": inlay}, context=context)

        assert (await session.scalars(select(Inlay.tray_id).where(Inlay.id != old_id))).all() == [tray_id]
        assert await _count(session, Inlay) == 1

    async def test_what_waits_in_the_session_is_replaced_too(
        self, session: KwikAsyncSession, context: NoUserCtx, box_id: int
    ) -> None:
        """Also with autoflush off: an item that was added to the collection, and one that names the box alone."""
        box = await session.get_one(Box, box_id, options=[selectinload(Box.items)])

        with session.no_autoflush:
            box.items.append(Item(name=UNSAVED))
            session.add(Item(name=UNSAVED, box_id=box_id))
            await Boxes().update_from_values(entity_id=box_id, values={"items": [Item(name=NEW)]}, context=context)

        assert await _items(session) == [NEW]

    async def test_an_old_row_among_the_new_ones_stays(
        self, session: KwikAsyncSession, context: NoUserCtx, box_id: int
    ) -> None:
        """It is the same object, with what was changed in it, and one of another box comes over."""
        other_id = await _a_box(session, SHOWN, items=["c", "d"])
        box = await session.get_one(Box, box_id, options=[selectinload(Box.items)])
        kept = box.items[1]
        taken = (await session.scalars(select(Item).where(Item.name == "c"))).one()

        with session.no_autoflush:
            kept.name = UNSAVED
            await Boxes().update_from_values(entity_id=box_id, values={"items": [kept, taken]}, context=context)

        assert {kept, taken} <= set(session)
        rows = await session.execute(select(Item.id, Item.name, Item.box_id).order_by(Item.name))
        assert [tuple(row) for row in rows] == [
            (taken.id, "c", box_id),
            (taken.id + 1, "d", other_id),
            (kept.id, UNSAVED, box_id),
        ]

    async def test_the_statements_of_a_replacement(
        self, session: KwikAsyncSession, context: NoUserCtx, box_id: int
    ) -> None:
        """One for the row and one for each relationship, before those that write."""
        held = await session.get_one(Box, box_id)
        values = {"items": [Item(name=NEW)], "things": [Item(name=NEW)], "lid": None}

        with captured_statements(session) as sent:
            assert await Boxes().update_from_values(entity_id=box_id, values=values, context=context) is held

        read, written = _statements(sent)[:3], _statements(sent)[3:]
        assert (read[0], sorted(read[1:])) == ("box", ["item", "lid"])
        assert sorted(written) == ["DELETE item", "DELETE lid", "INSERT item", "box"]

    async def test_a_many_to_one_is_set_without_a_statement_more(
        self, session: KwikAsyncSession, context: NoUserCtx, box_id: int
    ) -> None:
        """It changes the row itself, so it costs what a column costs."""
        room = Room()
        session.add(room)
        await session.flush()
        box = await session.get_one(Box, box_id)

        for values in ({"name": NEW}, {"room": room}):
            with captured_statements(session) as sent:
                await Boxes().update_from_values(entity_id=box_id, values=values, context=context)
            assert _statements(sent) == ["UPDATE box", "box"]

        assert box.room_id == room.id

    @pytest.mark.parametrize(("model", "name"), [(Folder, "notes"), (Folder, "drafts"), (Box, "seen")])
    async def test_what_sqlalchemy_does_not_replace(
        self, session: KwikAsyncSession, context: NoUserCtx, model: type[Box | Folder], name: str
    ) -> None:
        """One that is write-only, dynamic or `viewonly` is left to SQLAlchemy, which raises without a read."""
        row = model(name=SHOWN)
        session.add(row)
        await session.flush()
        session.expunge(row)
        held = await session.get_one(model, row.id)
        crud = _class("OfTheRow", (AutoCRUD[NoUserCtx, model, NewBox, BoxChange, int],), {})()

        with captured_statements(session) as sent, pytest.raises((InvalidRequestError, StatementError)):
            await crud.update_from_values(entity_id=held.id, values={name: []}, context=context)

        assert sent == []

    @pytest.mark.parametrize("options", [None, [], WHOLE], ids=["not held", "bare", "whole"])
    @pytest.mark.parametrize("attribute", ["select_options", "update_options"])
    async def test_a_collection_with_hidden_rows_is_not_replaced(
        self,
        session: KwikAsyncSession,
        context: NoUserCtx,
        options: list[ExecutableOption] | None,
        attribute: str,
    ) -> None:
        """They would stay behind, or be deleted unseen. Nothing is written, not even what waits in the session."""
        crud = type("SomeBoxes", (Boxes,), {attribute: (with_loader_criteria(Item, Item.name != HIDDEN),)})
        box_id = await _a_box(session, SHOWN, items=["a", HIDDEN])
        _held = None if options is None else await session.get_one(Box, box_id, options=options)
        refusal = (
            "^SomeBoxes cannot replace 'things': a with_loader_criteria of its options hides rows of Item, which "
            "would stay behind or be deleted$"
        )

        with session.no_autoflush:
            session.add(Room())
            with captured_statements(session) as sent, pytest.raises(TypeError, match=refusal):
                await crud().update_from_values(
                    entity_id=box_id, values={"name": NEW, "things": [Item(name=NEW)]}, context=context
                )
            assert set(_statements(sent)) <= {"box"}

        assert await session.scalar(select(Box.name)) == SHOWN
        assert await _items(session) == ["a", HIDDEN]

    @pytest.mark.parametrize("attribute", ["select_options", "update_options"])
    async def test_a_collection_that_the_options_narrow_is_not_replaced(
        self, session: KwikAsyncSession, context: NoUserCtx, attribute: str
    ) -> None:
        """The class leaves rows out with an `and_()`, which would be deleted unseen. Nothing is flushed for that."""
        option = selectinload(Box.items.and_(Item.name != HIDDEN))
        crud = type("SomeBoxes", (Boxes,), {attribute: (selectinload(Box.slips), option)})()
        box_id, waiting = await _a_box(session, SHOWN, items=["a", HIDDEN]), Room()
        refusal = (
            r"^SomeBoxes cannot replace 'things': an and_\(\) in its options leaves out rows of Item, which would be "
            "deleted unseen$"
        )

        with session.no_autoflush:
            session.add(waiting)
            with pytest.raises(TypeError, match=refusal):
                await crud.update_from_values(entity_id=box_id, values={"things": []}, context=context)

        assert waiting in session.new
        assert await _items(session) == ["a", HIDDEN]
        await crud.update_from_values(entity_id=box_id, values={"slips": []}, context=context)
        assert (await session.scalars(select(Slip.box_id))).all() == [None, None]

    async def test_what_the_options_narrow_behind_the_old_rows(
        self, session: KwikAsyncSession, context: NoUserCtx, box_id: int
    ) -> None:
        """They say nothing about which rows are replaced, and neither do the options for lists."""

        class Rooms(AutoCRUD[NoUserCtx, Room, NewBox, BoxChange, int]):
            select_options = (selectinload(Room.boxes).selectinload(Box.items.and_(Item.name != "a")),)
            list_options = (selectinload(Room.boxes.and_(Box.name != SHOWN)),)

        room_id = await session.scalar(select(Room.id))

        await Rooms().update_from_values(entity_id=room_id, values={"boxes": []}, context=context)

        assert await session.scalar(select(Box.room_id).where(Box.id == box_id)) is None

    @pytest.mark.parametrize("options", [None, [], [selectinload(Desk.tickets)]], ids=["not held", "bare", "whole"])
    @pytest.mark.parametrize("attribute", ["select_options", "update_options"])
    async def test_a_hidden_row_behind_the_old_ones_stops_the_update(
        self,
        session: KwikAsyncSession,
        context: NoUserCtx,
        options: list[ExecutableOption] | None,
        attribute: str,
    ) -> None:
        """It is not deleted unseen with its ticket, so the database refuses, as it does in a deletion."""
        crud = type("SomeDesks", (Desks,), {attribute: (with_loader_criteria(Stub, Stub.mark != HIDDEN),)})()
        desk = Desk(name=SHOWN, tickets=[Ticket(mark=SHOWN, stubs=[Stub(mark=SHOWN), Stub(mark=HIDDEN)])])
        session.add(desk)
        await session.flush()
        desk_id = desk.id
        session.expunge_all()
        held = None if options is None else await session.get_one(Desk, desk_id, options=options)

        with pytest.raises(IntegrityError):
            await crud.update_from_values(entity_id=desk_id, values={"tickets": []}, context=context)

        assert held is None or held in session
        assert sorted(await session.scalars(select(Stub.mark))) == [HIDDEN, SHOWN]
        assert not session.sync_session.dispatch.do_orm_execute

    @pytest.mark.parametrize("options", [None, []], ids=["not held", "bare"])
    @pytest.mark.parametrize("hidden", [Photo, Mount], ids=["by selectin", "joined"])
    @pytest.mark.parametrize("attribute", ["select_options", "update_options"])
    async def test_a_hidden_row_that_the_mapping_loads_behind_the_old_ones_stops_the_update(
        self,
        session: KwikAsyncSession,
        context: NoUserCtx,
        options: list[ExecutableOption] | None,
        hidden: type[Photo | Mount],
        attribute: str,
    ) -> None:
        """The old rows are read without the hidden ones that come with them, which are not deleted unseen."""
        crud = type("SomeAlbums", (Albums,), {attribute: (with_loader_criteria(hidden, hidden.mark != HIDDEN),)})()
        leaf = Leaf(photos=[Photo(mark=SHOWN), Photo(mark=HIDDEN)], mounts=[Mount(mark=SHOWN), Mount(mark=HIDDEN)])
        album = Album(leaves=[leaf])
        session.add(album)
        await session.flush()
        album_id = album.id
        session.expunge_all()
        _held = None if options is None else await session.get_one(Album, album_id, options=options)

        savepoint = await session.begin_nested()
        with pytest.raises(IntegrityError):
            await crud.update_from_values(entity_id=album_id, values={"leaves": []}, context=context)
        await savepoint.rollback()

        assert await _count(session, Leaf) == 1
        for model in (Photo, Mount):
            assert sorted(await session.scalars(select(model.mark))) == [HIDDEN, SHOWN]
        assert not session.sync_session.dispatch.do_orm_execute

    async def test_a_criteria_that_sqlalchemy_would_not_apply_there(
        self, session: KwikAsyncSession, context: NoUserCtx
    ) -> None:
        """One for a base class, without `include_aliases`, says what is hidden too. Nothing is flushed for that."""
        van = Van(sacks=[Sack(mark=HIDDEN)])
        session.add(van)
        await session.flush()

        class VansWithShownParcels(Vans):
            select_options = (with_loader_criteria(Parcel, Parcel.mark != HIDDEN),)

        waiting = Van()
        with session.no_autoflush:
            session.add(waiting)
            with pytest.raises(TypeError, match=r"cannot replace 'sacks'.* rows of Sack,"):
                await VansWithShownParcels().update_from_values(entity_id=van.id, values={"sacks": []}, context=context)

        assert waiting in session.new
        assert await _count(session, Sack) == 1

    async def test_a_criteria_on_another_class_lets_it_be_replaced(
        self, session: KwikAsyncSession, context: NoUserCtx, box_id: int
    ) -> None:
        """The boxes of `ShownBoxes` have hidden items, and no hidden slips."""
        await ShownBoxes().update_from_values(entity_id=box_id, values={"slips": []}, context=context)

        assert (await session.scalars(select(Slip.box_id))).all() == [None, None]

    async def test_beside_a_collection_that_the_mapping_joins(
        self, session: KwikAsyncSession, context: NoUserCtx
    ) -> None:
        """The row comes once for each ticket then, and is one desk."""
        desk = Desk(name=SHOWN, tickets=[Ticket(mark=SHOWN), Ticket(mark=HIDDEN)])
        session.add(desk)
        await session.flush()

        await Desks().update_from_values(entity_id=desk.id, values={"tickets": []}, context=context)

        assert await _count(session, Ticket) == 0

    async def test_a_duplicate_replaces_nothing(self, session: KwikAsyncSession, context: NoUserCtx) -> None:
        """The refusal of the write is a `DuplicatedEntityError`, and the transaction goes on."""
        desk = Desk(name=SHOWN, tickets=[Ticket(mark=SHOWN)])
        session.add_all([desk, Desk(name=NEW)])
        await session.flush()

        with pytest.raises(DuplicatedEntityError):
            await Desks().update_from_values(
                entity_id=desk.id, values={"name": NEW, "tickets": [Ticket(mark=NEW)]}, context=context
            )

        assert (await session.scalars(select(Ticket.mark))).all() == [SHOWN]

    async def test_a_refusal_of_what_waits_is_no_duplicate(self, session: KwikAsyncSession, context: NoUserCtx) -> None:
        """The flush before the read writes what the update did not bring."""
        desk = Desk(name=SHOWN)
        session.add_all([desk, Desk(name=NEW)])
        await session.flush()

        with session.no_autoflush:
            session.add(Desk(name=NEW))
            with pytest.raises(IntegrityError):
                await Desks().update_from_values(entity_id=desk.id, values={"tickets": []}, context=context)

    async def test_a_relationship_of_a_class_below(
        self, session: KwikAsyncSession, context: NoUserCtx, crate_ids: dict[str, int]
    ) -> None:
        """A class for parcels replaces the straps of one that is a crate."""
        crate_id = crate_ids[SHOWN]
        session.add(Strap(crate_id=crate_id))
        await session.flush()

        await Parcels().update_from_values(entity_id=crate_id, values={"straps": []}, context=context)

        assert await _count(session, Strap) == 0

    async def test_what_the_update_options_have_loaded_behind_the_old_rows(
        self, session: KwikAsyncSession, context: NoUserCtx, box_id: int
    ) -> None:
        """A listener or a validator can still read it while the collection is replaced."""
        room_id = await session.scalar(select(Room.id))
        seen = {}

        class Rooms(AutoCRUD[NoUserCtx, Room, NewBox, BoxChange, int]):
            update_options = (selectinload(Room.boxes).selectinload(Box.items),)

        def note(_room: Room, box: Box, *_: object) -> None:
            seen[box.id] = [item.name for item in box.items]

        event.listen(Room.boxes, "remove", note)
        try:
            await Rooms().update_from_values(entity_id=room_id, values={"boxes": []}, context=context)
        finally:
            event.remove(Room.boxes, "remove", note)

        assert seen == {box_id: ["a", "b"]}
        assert await session.scalar(select(Box.room_id).where(Box.id == box_id)) is None

    async def test_what_else_the_update_options_have_loaded(self, context: NoUserCtx, box_id: int) -> None:
        """Only the collection that is replaced is read again: a validator can read another one of the row."""
        crud = type("Named", (Boxes,), {"update_options": (selectinload(Box.slips),)})()
        seen: list[str] = []

        def note(box: Box, *_: object) -> None:
            seen.extend(slip.name for slip in box.slips)

        event.listen(Box.items, "append", note)
        try:
            await crud.update_from_values(entity_id=box_id, values={"items": [Item(name=NEW)]}, context=context)
        finally:
            event.remove(Box.items, "append", note)

        assert seen == ["a", "b"]

    @pytest.mark.parametrize("is_new", [True, False], ids=["new", "detached"])
    async def test_an_object_that_the_session_does_not_have(
        self, session: KwikAsyncSession, context: NoUserCtx, box_id: int, *, is_new: bool
    ) -> None:
        """An override may return one, as from a cache, or a new one where there is no row."""
        given = Box() if is_new else await session.get_one(Box, box_id, options=IN_PART)
        if not is_new:
            session.expunge_all()

        class Given(Boxes):
            async def get_if_exist(self, **_: object) -> Box:
                return given

        values = {"name": NEW, "items": [Item(name=NEW)]}
        updated = await Given().update_from_values(entity_id=box_id, values=values, context=context)

        assert updated is given
        assert (updated.id == box_id) is not is_new
        assert await _items(session) == (["a", "b", NEW] if is_new else [NEW])

    async def test_a_row_whose_key_was_changed(self, session: KwikAsyncSession, context: NoUserCtx) -> None:
        """The flush before the read writes the new key, by which the row is found then."""
        desk = Desk(name=SHOWN)
        session.add(desk)
        await session.flush()
        before, after = desk.id, desk.id + MANY

        with session.no_autoflush:
            desk.id = after
            updated = await Desks().update_from_values(
                entity_id=before, values={"tickets": [Ticket(mark=NEW)]}, context=context
            )

        assert updated is desk
        assert (await session.scalars(select(Ticket.desk_id))).all() == [after]

    async def test_a_row_that_is_gone(self, session: KwikAsyncSession, context: NoUserCtx) -> None:
        """Somebody else has deleted it, and the session still holds its object."""
        box = Box(name=SHOWN)
        session.add(box)
        await session.flush()
        box_id, boxes = box.id, Box.__table__
        await session.execute(boxes.delete().where(boxes.c.id == box_id))

        with pytest.raises(NoResultFound):
            await Boxes().update_from_values(entity_id=box_id, values={"items": []}, context=context)

    async def test_values_of_a_schema_that_are_no_objects(
        self, session: KwikAsyncSession, context: NoUserCtx, box_id: int
    ) -> None:
        """SQLAlchemy refuses what a nested schema becomes in the dump, and the old rows stay."""

        class NestedChange(BaseModel):
            items: list[NewBox]

        with captured_statements(session) as sent, pytest.raises(AttributeError, match="_sa_instance_state"):
            await Boxes().update(entity_id=box_id, obj_in=NestedChange(items=[NewBox(name=NEW)]), context=context)

        assert _statements(sent) == ["box", "box", "item"]
        session.expunge_all()
        assert await _items(session) == ["a", "b"]


GET = r"async def get\(self, \*, entity_id, context, options=None\)"
GET_IF_EXIST = r"async def get_if_exist\(self, \*, entity_id, context, options=None\)"
OF_THE_ROW = r"async def _get\(self, entity_id, context, options=None\)"
DELETE = r"async def delete\(self, \*, entity_id, context, options=\(\)\)"


async def _without(*_args: object, entity_id: int, context: Context) -> None:
    """Take no `options`."""


async def _by_position(_self: object, _entity_id: object, _context: object, options: object = None, /) -> None:
    """Take `options`, which cannot be given by their name."""


async def _with_any(*_args: object, **_given: object) -> None:
    """Take whatever comes."""


class TestAnOverride:
    """Kwik hands `options` on, so an override has to take them: that is said where the class is made."""

    @pytest.mark.parametrize(
        ("bases", "name", "line"),
        [
            ((Boxes,), "get", GET),
            ((Boxes,), "get_if_exist", GET_IF_EXIST),
            ((Boxes,), "_get", OF_THE_ROW),
            ((CRUDUsers[User],), "get", GET),
            ((CRUDRoles[Role],), "delete", DELETE),
            ((CRUDPermissions[Permission],), "delete", DELETE),
        ],
    )
    def test_an_override_without_options_is_refused(self, bases: tuple[Any, ...], name: str, line: str) -> None:
        """One of the class itself, one of a mixin before it, and one that is no plain function."""
        refused = pytest.raises(TypeError, match=rf"^Own\.{name} needs the argument options.*: {line}$")
        for override in (_without, staticmethod(_without), partial(_without), partialmethod(_without), _by_position):
            with refused:
                _class("Own", bases, {name: override})
        mixin = type("Own", (), {name: _without})
        with refused:
            _class("Mixed", (mixin, *bases), {})

    def test_what_takes_options_passes(self) -> None:
        """By their name or with everything else, and so does what has no signature, as a mock."""
        for override in (_with_any, staticmethod(_with_any), partial(_without, options=()), AsyncMock(), None):
            _class("Own", (Boxes,), dict.fromkeys(("get", "_get", "get_if_exist"), override))
            _class("Own", (CRUDRoles[Role],), {"delete": override})
        # A mixin behind the class is not used, and nobody calls the deletion of another class with options.
        _class("Own", (Boxes, type("Mixin", (), {"get": _without})), {})
        _class("Own", (Boxes,), {"delete": _without})

    def test_it_is_looked_at_again_in_a_class_below(self) -> None:
        """So also a method that somebody has put on a class later."""
        between = _class("Between", (Boxes,), {})
        between.get = _without
        with pytest.raises(TypeError, match=r"^Between\.get needs the argument options"):
            _class("Below", (between,), {})

    async def test_the_options_reach_each_override(self, context: NoUserCtx, box_id: int) -> None:
        """`get_if_exist` hands them to `get`, and that to `_get`, each as the line in the error has it."""
        seen = []

        class Noting(Boxes):
            async def get_if_exist(
                self, *, entity_id: int, context: NoUserCtx, options: Sequence[ExecutableOption] | None = None
            ) -> Box:
                seen.append(("get_if_exist", options))
                return await super().get_if_exist(entity_id=entity_id, context=context, options=options)

            async def get(
                self, *, entity_id: int, context: NoUserCtx, options: Sequence[ExecutableOption] | None = None
            ) -> Box | None:
                seen.append(("get", options))
                return await super().get(entity_id=entity_id, context=context, options=options)

            async def _get(self, entity_id: int, context: NoUserCtx, **given: Any) -> Box | None:  # noqa: ANN401
                seen.append(("_get", given["options"]))
                return await super()._get(entity_id, context, **given)

        await Noting().get_if_exist(entity_id=box_id, context=context)
        await Noting().update(entity_id=box_id, obj_in=BoxChange(name=NEW), context=context)

        assert seen == [(name, options) for options in (None, None) for name in ("get_if_exist", "get", "_get")]


def _class(name: str, bases: tuple[Any, ...], namespace: dict[str, Any]) -> Any:  # noqa: ANN401
    """Make a class as a class statement does, also of a base with types in brackets."""
    return new_class(name, bases, exec_body=lambda body: body.update(namespace))
