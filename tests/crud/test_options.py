"""
What each call of a CRUD class loads: `select_options`, `list_options`, `update_options` and the `options` of one call.

A `with_loader_criteria` of `select_options` says which rows there are, so it counts in every call, whatever it loads.
"""

import re
from functools import partial, partialmethod
from http import HTTPStatus
from types import new_class
from typing import TYPE_CHECKING, Any, ClassVar
from unittest.mock import AsyncMock

import pytest
from pydantic import BaseModel
from sqlalchemy import Column, ForeignKey, String, Table, event, func, inspect, select, update
from sqlalchemy.exc import IntegrityError
from sqlalchemy.orm import Mapped, mapped_column, relationship, selectinload, with_loader_criteria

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
from kwik.models import Base
from kwik.schemas import UserRegistration
from kwik.seed import seed_admin_user
from kwik.testing import Scenario, captured_statements, using
from tests.app_models import Permission, Role, User

if TYPE_CHECKING:
    from collections.abc import Callable, Sequence

    from sqlalchemy.orm import Session
    from sqlalchemy.sql.base import ExecutableOption

    from kwik.database import KwikAsyncSession
    from kwik.settings import BaseKwikSettings
    from kwik.testing import IdentityAwareTestClient
    from kwik.testing.fixtures.factories import RoleFactory, UserFactory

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


class Room(Base):
    """A room, in which boxes are."""

    __tablename__ = "kwik_test_options_room"

    id: Mapped[int] = mapped_column(primary_key=True)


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
    room: Mapped[Room | None] = relationship(lazy="raise")
    items: Mapped[list[Item]] = relationship(cascade="all, delete-orphan", lazy="raise", order_by="Item.id")
    slips: Mapped[list[Slip]] = relationship(lazy="raise", order_by="Slip.id")
    lid: Mapped[Lid | None] = relationship(cascade="all, delete-orphan", lazy="raise")
    tags: Mapped[list[Tag]] = relationship(secondary=_tags_of_boxes, lazy="raise", order_by="Tag.id")
    seen: Mapped[list[Item]] = relationship(viewonly=True, lazy="raise", order_by="Item.id")
    stamps: Mapped[list[Stamp]] = relationship(cascade="all, delete", passive_deletes=True, lazy="raise")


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


class NewBox(BaseModel):
    """What is needed for a box."""

    name: str


class BoxChange(BaseModel):
    """What an update may change."""

    name: str | None = None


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


def _statements(sent: Sequence[str]) -> list[str]:
    """Return the table of each statement that reads, and the verb and the table of each that writes."""
    found = []
    for statement in sent:
        verb = statement.split(maxsplit=1)[0]
        (table, *_) = re.findall(r"(?:FROM|UPDATE|INSERT INTO) kwik_test_options_(\w+)", statement)
        found.append(table if verb == "SELECT" else f"{verb} {table}")
    return found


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

    async def test_what_the_options_of_the_call_have_loaded_is_not_read_twice(
        self, session: KwikAsyncSession, context: NoUserCtx, box_id: int
    ) -> None:
        """The row was read again with them just before, also when the session held it with a part of its items."""
        held = await session.get_one(Box, box_id, options=IN_PART)

        with captured_statements(session) as sent:
            gone = await Boxes().delete(entity_id=box_id, context=context, options=(selectinload(Box.items),))

        assert gone is held
        assert _statements(sent).count("item") == 1
        assert await _count(session, Item) == 0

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

        assert seen == [(name, options) for options in (None, ()) for name in ("get_if_exist", "get", "_get")]


def _class(name: str, bases: tuple[Any, ...], namespace: dict[str, Any]) -> Any:  # noqa: ANN401
    """Make a class as a class statement does, also of a base with types in brackets."""
    return new_class(name, bases, exec_body=lambda body: body.update(namespace))
