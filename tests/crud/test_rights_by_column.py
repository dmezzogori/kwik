"""
Rights that a column of a user gives, when `permission_names` of the application reads it.

The guard looks at what a write of `crud_users` gives: nobody gives themselves or somebody else what they lack. In these
tests the surname of a user is their level, since kwik's own class has no column that is called so.
"""

import asyncio
import inspect
from annotationlib import Format
from http import HTTPStatus
from typing import TYPE_CHECKING, Any, Final

import pytest
from sqlalchemy import event, insert, select, update
from sqlalchemy.orm import selectinload, with_loader_criteria

from kwik.core.enum import Permissions
from kwik.crud import Context, CRUDUsers, crud_roles, crud_users
from kwik.exceptions import AccessDeniedError, DuplicatedEntityError, EntityNotFoundError
from kwik.models import UserRole
from kwik.runner import AsyncRunner
from kwik.schemas import UserProfileUpdate, UserRegistration
from kwik.testing import using
from tests.app_models import Permission, Role, User

if TYPE_CHECKING:
    from collections.abc import Callable, Sequence

    from kwik.crud import MaybeUserCtx, UserCtx
    from kwik.database import KwikAsyncSession
    from kwik.settings import BaseKwikSettings
    from kwik.testing import IdentityAwareTestClient
    from kwik.testing.fixtures.factories import RoleFactory, UserFactory
    from tests.shared import ReplaceCRUDUsers

READ = "shelf:read"
WRITE = "shelf:write"
ADMINISTRATION = frozenset({Permissions.role_update, Permissions.permission_update})
JUNIOR, CLERK, MANAGER = "junior", "clerk", "manager"
# Holds nothing now, and what a manager has as soon as somebody wakes the account.
RESTING = "resting"
# Holds a part of it, and would have the rest again.
LEARNING = "learning"
# Administers access control, and has nothing of the shelf.
OFFICER = "officer"
LEVELS: Final = {CLERK: {READ}, LEARNING: {READ}, MANAGER: {READ, WRITE}, OFFICER: ADMINISTRATION}
PASSWORD = "testpassword123"
# What an override takes as the sign to write something more.
SIGN = "Promoted"
DETAIL = "The change gives permissions that you lack"
MARK = "kwik_guarded_writes"
LOCAL_ONLY = 999_999


class ByLevel(CRUDUsers[User]):
    """The level of a user says what they may do."""

    async def permission_names(self, *, user: User, context: MaybeUserCtx) -> frozenset[str]:  # noqa: ARG002
        """Return what the level gives."""
        return frozenset(LEVELS.get(user.surname, ()))

    async def dormant_permission_names(self, *, user: User, context: MaybeUserCtx) -> frozenset[str]:  # noqa: ARG002
        """Return what somebody would have again."""
        return frozenset(LEVELS[MANAGER] if user.surname in {RESTING, LEARNING} else ())


@pytest.fixture(autouse=True)
def _by_level(replace_crud_users: ReplaceCRUDUsers) -> None:
    """Let the level decide, unless a test gives another class."""
    replace_crud_users(ByLevel)


@pytest.fixture
async def staff(user_factory: UserFactory) -> dict[str, User]:
    """Return a user of each level, by the level."""
    levels = (JUNIOR, CLERK, MANAGER, RESTING, OFFICER)
    return {
        level: await user_factory(name=f"A {level}", surname=level, email=f"{level}@example.com") for level in levels
    }


def registration(level: str, *, name: str = "New", email: str = "new@example.com") -> UserRegistration:
    """Return the registration of a user of this level."""
    return UserRegistration(name=name, surname=level, email=email, password=PASSWORD)


async def level_in_the_database(session: KwikAsyncSession, user_id: int) -> str | None:
    """Return the level in the row, whatever an object has."""
    return await session.scalar(select(User.surname).where(User.id == user_id))


async def set_level(caller: User, target: User, level: str, session: KwikAsyncSession) -> User:
    """Let the caller give the target a level."""
    context = Context(session=session, user=caller)
    return await crud_users.update(entity_id=target.id, obj_in=UserProfileUpdate(surname=level), context=context)


class TestAnUpdate:
    """What an account holds after the write and did not hold before, the caller needs."""

    @pytest.mark.parametrize(
        ("caller", "target", "level"),
        [
            (CLERK, JUNIOR, MANAGER),
            (CLERK, CLERK, MANAGER),
            (JUNIOR, RESTING, CLERK),
            # Administering access control is no reason to hand out what one lacks.
            (OFFICER, JUNIOR, CLERK),
            (OFFICER, RESTING, MANAGER),
            (OFFICER, JUNIOR, LEARNING),
            # Both lose something by it.
            (OFFICER, OFFICER, CLERK),
        ],
    )
    async def test_to_a_level_with_more(
        self, session: KwikAsyncSession, staff: dict[str, User], caller: str, target: str, level: str
    ) -> None:
        """It is refused for somebody else and for oneself, and the caller can go on and commit."""
        with pytest.raises(AccessDeniedError) as refusal:
            await set_level(staff[caller], staff[target], level, session)

        assert refusal.value.detail == DETAIL
        assert (staff[caller].surname, staff[target].surname) == (caller, target)
        assert (staff[caller].name, staff[target].name) == (f"A {caller}", f"A {target}")
        await session.commit()
        assert await level_in_the_database(session, staff[target].id) == target

    @pytest.mark.parametrize(
        ("caller", "target", "level"),
        [
            (CLERK, JUNIOR, CLERK),
            (MANAGER, JUNIOR, MANAGER),
            (MANAGER, RESTING, MANAGER),
            (MANAGER, MANAGER, CLERK),
            (CLERK, CLERK, JUNIOR),
            (JUNIOR, MANAGER, CLERK),
            (JUNIOR, MANAGER, MANAGER),
        ],
    )
    async def test_to_a_level_with_nothing_that_the_caller_lacks(
        self, session: KwikAsyncSession, staff: dict[str, User], caller: str, target: str, level: str
    ) -> None:
        """Whoever holds it may give it, and everybody may take away and lower themselves."""
        updated = await set_level(staff[caller], staff[target], level, session)

        assert updated is staff[target]
        assert await level_in_the_database(session, updated.id) == level

    async def test_of_something_else(self, session: KwikAsyncSession, staff: dict[str, User]) -> None:
        """A new name gives nothing, also to an account that holds or would have more than the caller."""
        context = Context(session=session, user=staff[JUNIOR])

        for target in (MANAGER, RESTING):
            updated = await crud_users.update(
                entity_id=staff[target].id, obj_in=UserProfileUpdate(name="Renamed"), context=context
            )
            assert (updated.name, updated.surname) == ("Renamed", target)

    async def test_from_values(self, session: KwikAsyncSession, staff: dict[str, User]) -> None:
        """The method that takes values is the same."""
        context, target_id = Context(session=session, user=staff[CLERK]), staff[JUNIOR].id

        with pytest.raises(AccessDeniedError):
            await crud_users.update_from_values(entity_id=target_id, values={"surname": MANAGER}, context=context)
        await crud_users.update_from_values(entity_id=target_id, values={"surname": CLERK}, context=context)

        assert await level_in_the_database(session, target_id) == CLERK

    async def test_the_line_in_the_log(
        self, session: KwikAsyncSession, staff: dict[str, User], loguru_messages: list[str]
    ) -> None:
        """It names both accounts and what is lacking, and no value of a column."""
        with pytest.raises(AccessDeniedError):
            await set_level(staff[CLERK], staff[JUNIOR], MANAGER, session)

        (line,) = [each for each in loguru_messages if "WARNING" in each]
        for part in (f"refused user {staff[CLERK].id} ", f"on user {staff[JUNIOR].id}:", f"['{WRITE}']"):
            assert part in line
        assert not any(value in line for value in (MANAGER, JUNIOR, READ))

    async def test_of_nobody(self, session: KwikAsyncSession, staff: dict[str, User]) -> None:
        """An account that is not there is the error that it was, also for an ID that no row can have."""
        for entity_id in (LOCAL_ONLY, 2**40):
            with pytest.raises(EntityNotFoundError):
                await crud_users.update(
                    entity_id=entity_id,
                    obj_in=UserProfileUpdate(surname=CLERK),
                    context=Context(session=session, user=staff[CLERK]),
                )
        assert not session.info[MARK]


class TestWhatIsDormant:
    """What an account would have again without being given it is given too."""

    async def test_for_somebody_who_lacks_it(self, session: KwikAsyncSession, staff: dict[str, User]) -> None:
        """It is refused, for somebody else and for oneself, unless the caller administers access control."""
        for target in (JUNIOR, CLERK):
            with pytest.raises(AccessDeniedError):
                await set_level(staff[CLERK], staff[target], RESTING, session)

        for caller in (OFFICER, MANAGER):
            updated = await set_level(staff[caller], staff[JUNIOR], RESTING, session)
            assert updated.surname == RESTING
            await set_level(staff[MANAGER], updated, JUNIOR, session)

    async def test_of_what_was_held(self, session: KwikAsyncSession, staff: dict[str, User]) -> None:
        """A right that only falls asleep was not given."""
        assert (await set_level(staff[JUNIOR], staff[MANAGER], RESTING, session)).surname == RESTING


class TestACreation:
    """A new account has nothing before."""

    @pytest.mark.parametrize("values", [False, True])
    async def test_above_the_caller(
        self,
        session: KwikAsyncSession,
        staff: dict[str, User],
        loguru_messages: list[str],
        values: bool,  # noqa: FBT001
    ) -> None:
        """It is refused, and nothing is left; the line in the log says that there is no such account."""
        context = Context(session=session, user=staff[CLERK])

        async def create(level: str) -> User:
            sent = registration(level)
            if not values:
                return await crud_users.create(obj_in=sent, context=context)
            row = sent.model_dump(exclude={"password"}) | {"hashed_password": "x"}
            return await crud_users.create_from_values(values=row, context=context)

        with pytest.raises(AccessDeniedError) as refusal:
            await create(MANAGER)
        assert refusal.value.detail == DETAIL
        assert any(f"refused user {staff[CLERK].id} an action on a new user:" in line for line in loguru_messages)
        assert await crud_users.get_by_email(email="new@example.com", context=context) is None
        assert not [held for held in session if isinstance(held, User) and held.name == "New"]

        assert (await create(CLERK)).surname == CLERK
        await session.commit()

    async def test_if_it_does_not_exist(self, session: KwikAsyncSession, staff: dict[str, User]) -> None:
        """One that is found is not written, and one that is missing is created by `create`."""
        context = Context(session=session, user=staff[CLERK])

        found = await crud_users.create_if_not_exist(
            obj_in=registration(MANAGER), context=context, filters={"email": staff[MANAGER].email}
        )
        assert found is staff[MANAGER]
        with pytest.raises(AccessDeniedError):
            await crud_users.create_if_not_exist(
                obj_in=registration(MANAGER), context=context, filters={"email": "new@example.com"}
            )


async def with_the_object(session: KwikAsyncSession, user: User) -> None:  # noqa: ARG001
    """Write the level as most do, and leave the flush to others."""
    user.surname = MANAGER


async def with_a_statement(session: KwikAsyncSession, user: User) -> None:
    """Write the level past the object, which keeps the old one."""
    await session.execute(
        update(User).where(User.id == user.id).values(surname=MANAGER), execution_options={"synchronize_session": False}
    )


def promoting(write: Callable[..., Any], base: type[CRUDUsers] = ByLevel) -> type[CRUDUsers]:
    """Return a class that writes the level after kwik has written the row, for a user with the name `SIGN`."""

    class Promoting(base):
        async def create(self, *, obj_in: UserRegistration, context: MaybeUserCtx) -> User:
            user = await super().create(obj_in=obj_in, context=context)
            if obj_in.name == SIGN:
                await write(context.session, user)
            return user

        async def update(self, *, entity_id: int, obj_in: UserProfileUpdate, context: MaybeUserCtx) -> User:
            user = await super().update(entity_id=entity_id, obj_in=obj_in, context=context)
            if obj_in.name == SIGN:
                await write(context.session, user)
            return user

    return Promoting


class TestAnOverride:
    """The guard is around the outermost call, so it sees what a class of the application writes."""

    @pytest.mark.parametrize("write", [with_the_object, with_a_statement])
    async def test_that_writes_after_kwik(
        self,
        session: KwikAsyncSession,
        staff: dict[str, User],
        replace_crud_users: ReplaceCRUDUsers,
        write: Callable[..., Any],
    ) -> None:
        """In an update and in a creation, through the object and past it."""
        replace_crud_users(promoting(write))
        context = Context(session=session, user=staff[CLERK])

        with pytest.raises(AccessDeniedError):
            await crud_users.update(entity_id=staff[JUNIOR].id, obj_in=UserProfileUpdate(name=SIGN), context=context)
        with pytest.raises(AccessDeniedError):
            await crud_users.create(obj_in=registration(JUNIOR, name=SIGN), context=context)

        assert (staff[JUNIOR].name, staff[JUNIOR].surname) == (f"A {JUNIOR}", JUNIOR)
        await session.commit()
        assert not (await session.scalars(select(User).where(User.name == SIGN))).all()

        context = Context(session=session, user=staff[MANAGER])
        await crud_users.update(entity_id=staff[JUNIOR].id, obj_in=UserProfileUpdate(name=SIGN), context=context)
        assert await level_in_the_database(session, staff[JUNIOR].id) == MANAGER

    async def test_that_writes_in_a_session_without_autoflush(
        self, session: KwikAsyncSession, staff: dict[str, User], replace_crud_users: ReplaceCRUDUsers
    ) -> None:
        """What waits in the session at the end of the call is a part of it."""
        replace_crud_users(promoting(with_the_object))
        sign = UserProfileUpdate(name=SIGN)

        with session.no_autoflush:
            with pytest.raises(AccessDeniedError):
                await crud_users.update(
                    entity_id=staff[JUNIOR].id, obj_in=sign, context=Context(session=session, user=staff[CLERK])
                )
            await crud_users.update(
                entity_id=staff[JUNIOR].id, obj_in=sign, context=Context(session=session, user=staff[MANAGER])
            )

        assert await level_in_the_database(session, staff[JUNIOR].id) == MANAGER

    async def test_that_comes_from_a_mixin(
        self, session: KwikAsyncSession, staff: dict[str, User], replace_crud_users: ReplaceCRUDUsers
    ) -> None:
        """A class that kwik does not know defines the method, and the order of the classes is that of Python."""
        calls: list[str] = []

        class Mixin:
            async def update(self, **given: Any) -> User:  # noqa: ANN401
                calls.append("mixin")
                user = await super().update(**given)
                user.surname = MANAGER
                return user

        class Between(Mixin):
            async def update(self, **given: Any) -> User:  # noqa: ANN401
                calls.append("between")
                return await super().update(**given)

        class WithMixin(Mixin, ByLevel): ...

        class Derived(WithMixin, Between): ...

        replace_crud_users(Derived)
        with pytest.raises(AccessDeniedError):
            await set_level(staff[CLERK], staff[JUNIOR], CLERK, session)

        assert calls == ["between", "mixin"]

    async def test_that_takes_its_arguments_by_position(
        self, session: KwikAsyncSession, staff: dict[str, User], replace_crud_users: ReplaceCRUDUsers
    ) -> None:
        """It works as it did, and is looked at all the same."""

        class ByPosition(ByLevel):
            async def update(self, entity_id: int, obj_in: UserProfileUpdate, context: MaybeUserCtx) -> User:
                user = await super().update(entity_id=entity_id, obj_in=obj_in, context=context)
                user.surname = obj_in.surname or MANAGER
                return user

        replace_crud_users(ByPosition)
        context, target_id = Context(session=session, user=staff[CLERK]), staff[JUNIOR].id
        write: Any = crud_users.update

        with pytest.raises(AccessDeniedError):
            await write(target_id, UserProfileUpdate(name=SIGN), context)
        assert (await write(target_id, UserProfileUpdate(surname=CLERK), context)).surname == CLERK
        with pytest.raises(TypeError, match="obj_in"):
            await write(target_id)

    async def test_that_creates_and_writes_others(
        self, session: KwikAsyncSession, staff: dict[str, User], replace_crud_users: ReplaceCRUDUsers
    ) -> None:
        """An account that it creates beside the one that it returns is looked at, and so is one that it updates."""

        class WithOthers(ByLevel):
            async def create(self, *, obj_in: UserRegistration, context: MaybeUserCtx) -> User:
                user = await super().create(obj_in=obj_in, context=context)
                if obj_in.name == "With a second":
                    await super().create(obj_in=registration(MANAGER, email="second@example.com"), context=context)
                elif obj_in.name == "With an update":
                    await self.update(entity_id=user.id, obj_in=UserProfileUpdate(surname=MANAGER), context=context)
                elif obj_in.name == "With another":
                    other = UserProfileUpdate(surname=MANAGER)
                    await self.update(entity_id=staff[JUNIOR].id, obj_in=other, context=context)
                return user

        replace_crud_users(WithOthers)
        context = Context(session=session, user=staff[CLERK])

        for name in ("With a second", "With an update", "With another"):
            with pytest.raises(AccessDeniedError):
                await crud_users.create(obj_in=registration(JUNIOR, name=name), context=context)
            assert not session.info[MARK]
        assert (await crud_users.create(obj_in=registration(JUNIOR), context=context)).surname == JUNIOR

    async def test_that_gives_the_rest_to_a_method_for_values(
        self, session: KwikAsyncSession, staff: dict[str, User], replace_crud_users: ReplaceCRUDUsers
    ) -> None:
        """One guard for both: what is too much in between and right at the end is right."""
        asked: list[int] = []

        class ThroughValues(ByLevel):
            async def permission_names(self, *, user: User, context: MaybeUserCtx) -> frozenset[str]:
                asked.append(user.id)
                return await super().permission_names(user=user, context=context)

            async def update(self, *, entity_id: int, obj_in: UserProfileUpdate, context: MaybeUserCtx) -> User:
                await self.update_from_values(entity_id=entity_id, values={"surname": MANAGER}, context=context)
                return await super().update(entity_id=entity_id, obj_in=obj_in, context=context)

        replace_crud_users(ThroughValues)
        caller, target = staff[CLERK], staff[JUNIOR]

        await set_level(caller, target, CLERK, session)

        assert sorted(asked) == sorted([caller.id, target.id] * 2)

    async def test_that_fails(
        self, session: KwikAsyncSession, staff: dict[str, User], replace_crud_users: ReplaceCRUDUsers
    ) -> None:
        """After an error or a cancellation the next write has a guard again."""
        failures: list[BaseException] = [LookupError(), asyncio.CancelledError()]

        class Failing(ByLevel):
            async def update(self, *, entity_id: int, obj_in: UserProfileUpdate, context: MaybeUserCtx) -> User:
                user = await super().update(entity_id=entity_id, obj_in=obj_in, context=context)
                if failures:
                    raise failures.pop()
                return user

        replace_crud_users(Failing)
        for error in (asyncio.CancelledError, LookupError, AccessDeniedError):
            with pytest.raises(error):
                await set_level(staff[CLERK], staff[JUNIOR], MANAGER, session)
            assert not session.info[MARK]
            # Nothing is read after a cancellation.
            await session.refresh(staff[JUNIOR])

    async def test_that_hands_over(
        self, session: KwikAsyncSession, staff: dict[str, User], replace_crud_users: ReplaceCRUDUsers
    ) -> None:
        """What counts is what the caller held before: they may give their own level away."""

        class OneManager(ByLevel):
            async def update(self, *, entity_id: int, obj_in: UserProfileUpdate, context: MaybeUserCtx) -> User:
                if obj_in.surname == MANAGER:
                    await context.session.execute(update(User).where(User.surname == MANAGER).values(surname=JUNIOR))
                return await super().update(entity_id=entity_id, obj_in=obj_in, context=context)

        replace_crud_users(OneManager)
        await set_level(staff[MANAGER], staff[JUNIOR], MANAGER, session)

        assert (staff[MANAGER].surname, staff[JUNIOR].surname) == (JUNIOR, MANAGER)


class TestTheWrapper:
    """A method of a class stays what it was for everybody who looks at it."""

    def test_what_it_keeps(self) -> None:
        """The signature, the text, the name, and that it is a coroutine function."""

        class Own(ByLevel):
            async def update(self, *, entity_id: int, obj_in: UserProfileUpdate, context: MaybeUserCtx) -> User:
                """Update as the application does."""
                return await super().update(entity_id=entity_id, obj_in=obj_in, context=context)

        for method in (Own.update, Own().update, CRUDUsers.update, CRUDUsers.create, Own.create_from_values):
            assert inspect.iscoroutinefunction(method)
            assert "context" in inspect.signature(method, annotation_format=Format.FORWARDREF).parameters
        assert Own.update.__doc__ == "Update as the application does."
        assert Own.update.__qualname__.endswith("Own.update")
        assert Own().create.__func__ is CRUDUsers.create

    def test_one_that_is_taken_over(self) -> None:
        """A method of another class of users has a guard already, and gets no second one."""

        class Other(ByLevel):
            async def update(self, *, entity_id: int, obj_in: UserProfileUpdate, context: MaybeUserCtx) -> User:
                return await super().update(entity_id=entity_id, obj_in=obj_in, context=context)

        class TakesOver(ByLevel):
            update = Other.update
            create_from_values = CRUDUsers.create_from_values

        assert TakesOver.update is Other.update
        assert TakesOver.create_from_values is CRUDUsers.create_from_values

    async def test_a_static_method(
        self, session: KwikAsyncSession, staff: dict[str, User], replace_crud_users: ReplaceCRUDUsers
    ) -> None:
        """It gets no object, as before, and is looked at."""

        class Static(ByLevel):
            @staticmethod
            async def update(*, entity_id: int, obj_in: UserProfileUpdate, context: MaybeUserCtx) -> User:
                user = await context.session.get_one(User, entity_id)
                user.surname = obj_in.surname or user.surname
                return user

        replace_crud_users(Static)
        assert list(inspect.signature(Static().update, annotation_format=Format.FORWARDREF).parameters) == [
            "entity_id",
            "obj_in",
            "context",
        ]
        with pytest.raises(AccessDeniedError):
            await set_level(staff[CLERK], staff[JUNIOR], MANAGER, session)
        assert (await set_level(staff[CLERK], staff[JUNIOR], CLERK, session)).surname == CLERK


class TestTheCaller:
    """A column of one account may give rights to another: the caller may not gain any."""

    async def test_what_somebody_elses_row_gives_them(
        self, session: KwikAsyncSession, staff: dict[str, User], replace_crud_users: ReplaceCRUDUsers
    ) -> None:
        """The update of a manager, who names the caller as the deputy, gives the manager nothing."""

        class WithDeputies(ByLevel):
            """Whoever a manager's name names has the rights of a manager."""

            async def permission_names(self, *, user: User, context: MaybeUserCtx) -> frozenset[str]:
                deputy_of = select(User.id).where(User.name == f"Away, {user.id}", User.surname == MANAGER)
                if await context.session.scalar(deputy_of) is not None:
                    return frozenset(LEVELS[MANAGER])
                return await super().permission_names(user=user, context=context)

        replace_crud_users(WithDeputies)
        caller, manager = staff[CLERK], staff[MANAGER]
        away = UserProfileUpdate(name=f"Away, {caller.id}")

        with pytest.raises(AccessDeniedError):
            await crud_users.update(entity_id=manager.id, obj_in=away, context=Context(session=session, user=caller))
        assert manager.name == f"A {MANAGER}"
        # The manager names a deputy, and holds what that gives.
        await crud_users.update(entity_id=manager.id, obj_in=away, context=Context(session=session, user=manager))
        assert await crud_users.has_permissions(
            user=caller, permissions=[WRITE], context=Context(session=session, user=caller)
        )

    async def test_an_object_that_is_not_in_the_session(
        self, session: KwikAsyncSession, staff: dict[str, User], replace_crud_users: ReplaceCRUDUsers
    ) -> None:
        """What counts is the row, and the object of the caller may have another level or none that it can read."""
        caller = staff[CLERK]
        session.expunge(caller)
        for write in (with_the_object, with_a_statement):
            replace_crud_users(promoting(write))
            with pytest.raises(AccessDeniedError):
                await set_level(caller, caller, MANAGER, session)
            with pytest.raises(AccessDeniedError):
                await crud_users.update(
                    entity_id=caller.id,
                    obj_in=UserProfileUpdate(name=SIGN),
                    context=Context(session=session, user=caller),
                )
        assert (await set_level(caller, staff[JUNIOR], CLERK, session)).surname == CLERK

        held = staff[MANAGER]
        session.expire(held)
        assert (await set_level(held, staff[JUNIOR], MANAGER, session)).surname == MANAGER

    async def test_one_without_a_row(self, session: KwikAsyncSession, staff: dict[str, User]) -> None:
        """A context may have a user whom only the application knows."""
        robot = User(id=LOCAL_ONLY, name="Robot", surname=CLERK, email="robot@example.com", hashed_password="x")

        with pytest.raises(AccessDeniedError):
            await set_level(robot, staff[JUNIOR], MANAGER, session)
        assert (await set_level(robot, staff[JUNIOR], CLERK, session)).surname == CLERK


class TestWhatIsLoaded:
    """The guard reads an account as the next request loads it, and takes nothing from the objects."""

    async def test_a_rule_that_reads_a_relationship(
        self,
        session: KwikAsyncSession,
        staff: dict[str, User],
        role_factory: RoleFactory,
        replace_crud_users: ReplaceCRUDUsers,
    ) -> None:
        """It is loaded by the options, and read again after a statement that the object does not notice."""
        role = await role_factory(name="bakers", permissions=[WRITE])

        class ByRelationship(CRUDUsers[User]):
            select_options = (selectinload(User.roles).selectinload(Role.permissions),)

            async def permission_names(self, *, user: User, context: MaybeUserCtx) -> frozenset[str]:  # noqa: ARG002
                return frozenset(permission.name for role in user.roles for permission in role.permissions)

            async def update(self, *, entity_id: int, obj_in: UserProfileUpdate, context: MaybeUserCtx) -> User:
                user = await super().update(entity_id=entity_id, obj_in=obj_in, context=context)
                assigned = {"user_id": user.id, "role_id": role.id, "creator_user_id": user.id}
                await context.session.execute(insert(UserRole).values(**assigned))
                return user

        replace_crud_users(ByRelationship)
        caller = staff[CLERK]

        for target in (JUNIOR, CLERK):
            with pytest.raises(AccessDeniedError):
                await set_level(caller, staff[target], CLERK, session)
        assert not (await session.scalars(select(UserRole).where(UserRole.role_id == role.id))).all()

    async def test_a_row_that_the_options_leave_out(
        self, session: KwikAsyncSession, staff: dict[str, User], replace_crud_users: ReplaceCRUDUsers
    ) -> None:
        """Nobody gives a level by hiding the account at the same time."""

        class Hiding(promoting(with_the_object)):
            select_options = (with_loader_criteria(User, User.surname != MANAGER),)

        replace_crud_users(Hiding)
        with pytest.raises(AccessDeniedError):
            await crud_users.update(
                entity_id=staff[JUNIOR].id,
                obj_in=UserProfileUpdate(name=SIGN),
                context=Context(session=session, user=staff[CLERK]),
            )

    async def test_what_the_objects_have_loaded(
        self,
        session: KwikAsyncSession,
        staff: dict[str, User],
        role_factory: RoleFactory,
        admin_context: UserCtx,
        replace_crud_users: ReplaceCRUDUsers,
    ) -> None:
        """An override loads more for its answer, and that is still there, also in what the options load."""

        class LoadsMore(ByLevel):
            select_options = (selectinload(User.roles),)

            async def update(self, *, entity_id: int, obj_in: UserProfileUpdate, context: MaybeUserCtx) -> User:
                user = await super().update(entity_id=entity_id, obj_in=obj_in, context=context)
                for each in user.roles:
                    await context.session.refresh(each, ["permissions", "user_count"])
                return user

        replace_crud_users(LoadsMore)
        role = await role_factory(name="bakers", permissions=[READ])
        caller = staff[CLERK]
        for user in (caller, staff[JUNIOR]):
            await crud_roles.assign_user(role=role, user=user, context=admin_context)

        updated = await set_level(caller, staff[JUNIOR], CLERK, session)

        ((held, *rest),) = [
            [(each.name, each.user_count, [p.name for p in each.permissions]) for each in updated.roles]
        ]
        assert (held, rest) == (("bakers", 2, [READ]), [])


class TestOtherSources:
    """`permission_names` is not the only method that an application may have replaced."""

    async def test_the_old_list(
        self, session: KwikAsyncSession, staff: dict[str, User], replace_crud_users: ReplaceCRUDUsers
    ) -> None:
        """A class from before kwik 2.3 replaces `get_permissions` and `has_permissions`."""
        rows = {name: Permission(name=name, creator_user_id=staff[CLERK].id) for name in (READ, WRITE)}
        session.add_all(rows.values())
        await session.flush()

        class OldRule(CRUDUsers[User]):
            async def get_permissions(self, *, user: User, context: MaybeUserCtx) -> list[Permission]:  # noqa: ARG002
                return [rows[name] for name in sorted(LEVELS.get(user.surname, ()))]

            async def has_permissions(self, *, user: User, permissions: Sequence[str], context: MaybeUserCtx) -> bool:
                held = {permission.name for permission in await self.get_permissions(user=user, context=context)}
                return held.issuperset(permissions)

        replace_crud_users(OldRule)
        for target in (JUNIOR, CLERK):
            with pytest.raises(AccessDeniedError):
                await set_level(staff[CLERK], staff[target], MANAGER, session)
        assert (await set_level(staff[CLERK], staff[JUNIOR], CLERK, session)).surname == CLERK

    async def test_what_is_dormant_alone(
        self, session: KwikAsyncSession, staff: dict[str, User], replace_crud_users: ReplaceCRUDUsers
    ) -> None:
        """A class may leave the rest to kwik, and say what an account would have again."""

        class OnlyDormant(CRUDUsers[User]):
            dormant_permission_names = ByLevel.dormant_permission_names

        replace_crud_users(OnlyDormant)
        with pytest.raises(AccessDeniedError):
            await set_level(staff[CLERK], staff[JUNIOR], RESTING, session)

    async def test_a_rule_that_asks_beside_the_names(
        self, session: KwikAsyncSession, staff: dict[str, User], replace_crud_users: ReplaceCRUDUsers
    ) -> None:
        """Somebody whom `has_permissions` lets do everything may give everything, as with the other guards."""

        class WithOneWhoMayDoAll(ByLevel):
            async def has_permissions(self, *, user: User, permissions: Sequence[str], context: MaybeUserCtx) -> bool:
                may_do_all = user.id == staff[OFFICER].id
                return may_do_all or await super().has_permissions(user=user, permissions=permissions, context=context)

        replace_crud_users(WithOneWhoMayDoAll)
        assert (await set_level(staff[OFFICER], staff[JUNIOR], MANAGER, session)).surname == MANAGER
        with pytest.raises(AccessDeniedError):
            await set_level(staff[CLERK], staff[JUNIOR], OFFICER, session)


class TestTheSwitch:
    """`PRIVILEGE_ESCALATION_GUARD=False` in the settings of what runs switches the guard off."""

    async def test_in_a_script_without_settings(self, session: KwikAsyncSession, staff: dict[str, User]) -> None:
        """Nobody has switched it off; with settings that do, it is off."""
        with pytest.raises(AccessDeniedError):
            await set_level(staff[CLERK], staff[JUNIOR], MANAGER, session)

    async def test_with_the_settings_of_the_process(
        self, settings: BaseKwikSettings, session: KwikAsyncSession, staff: dict[str, User]
    ) -> None:
        """Those of `use_settings`, here in a test."""
        off = settings.model_copy(update={"PRIVILEGE_ESCALATION_GUARD": False})
        with using(settings=settings), pytest.raises(AccessDeniedError):
            await set_level(staff[CLERK], staff[JUNIOR], MANAGER, session)
        with using(settings=off):
            assert (await set_level(staff[CLERK], staff[JUNIOR], MANAGER, session)).surname == MANAGER

    @pytest.mark.parametrize(("guard", "answer"), [(True, HTTPStatus.FORBIDDEN), (False, HTTPStatus.OK)])
    async def test_in_a_request(  # noqa: PLR0913, PLR0917
        self,
        settings: BaseKwikSettings,
        session: KwikAsyncSession,
        staff: dict[str, User],
        identity_aware_client: IdentityAwareTestClient,
        monkeypatch: pytest.MonkeyPatch,
        guard: bool,  # noqa: FBT001
        answer: HTTPStatus,
    ) -> None:
        """Nobody gives themselves a level through the route for one's own account."""
        monkeypatch.setattr(settings, "PRIVILEGE_ESCALATION_GUARD", guard)

        given = await identity_aware_client.put_as(staff[CLERK], "/api/v1/users/me", json={"surname": MANAGER})

        assert given.status_code == answer, given.text
        assert await level_in_the_database(session, staff[CLERK].id) == (CLERK if guard else MANAGER)

    @pytest.mark.parametrize("guard", [True, False])
    def test_in_a_run(self, settings: BaseKwikSettings, regular_user: User, guard: bool) -> None:  # noqa: FBT001
        """A task or a script has the settings of its runner."""
        own = settings.model_copy(update={"PRIVILEGE_ESCALATION_GUARD": guard})

        async def raise_oneself() -> str:
            async with runner.transaction() as session:
                user = await session.get_one(User, regular_user.id)
                try:
                    await set_level(user, user, MANAGER, session)
                except AccessDeniedError:
                    return "refused"
                level = user.surname
                await session.rollback()
                return level

        runner = AsyncRunner(lambda: own)
        assert runner.run(raise_oneself) == ("refused" if guard else MANAGER)

    async def test_a_context_without_a_user(self, session: KwikAsyncSession, staff: dict[str, User]) -> None:
        """Nobody is there whose rights would count, as in a registration or a seed."""
        context = Context(session=session, user=None)

        created = await crud_users.create(obj_in=registration(MANAGER), context=context)
        updated = await crud_users.update(
            entity_id=staff[JUNIOR].id, obj_in=UserProfileUpdate(surname=MANAGER), context=context
        )

        assert (created.surname, updated.surname) == (MANAGER, MANAGER)


async def test_an_email_that_somebody_has(session: KwikAsyncSession, staff: dict[str, User]) -> None:
    """The methods that take values raise the error of the other two, and the transaction can go on."""
    taken = {"email": staff[MANAGER].email}
    row = registration(CLERK).model_dump(exclude={"password"}) | {"hashed_password": "x"} | taken
    for rule in (CRUDUsers, ByLevel):
        with using(crud_users=rule()):
            context = Context(session=session, user=staff[CLERK])
            with pytest.raises(DuplicatedEntityError):
                await crud_users.create_from_values(values=row, context=context)
            with pytest.raises(DuplicatedEntityError):
                await crud_users.update_from_values(entity_id=staff[JUNIOR].id, values=taken, context=context)
            assert staff[JUNIOR].email == f"{JUNIOR}@example.com"


# Every statement that kwik 2.9.0 sends for each of these, those of the savepoints included.
STATEMENTS_OF_2_9: Final = {"create": 4, "update": 4, "POST /users/": 11, "PUT /users/{id}": 12, "assignment": 14}


async def test_kwiks_own_rule_costs_nothing(
    session: KwikAsyncSession,
    admin_user: User,
    identity_aware_client: IdentityAwareTestClient,
    role_factory: RoleFactory,
    replace_crud_users: ReplaceCRUDUsers,
) -> None:
    """Without a rule of the application as many statements are sent as by kwik 2.9.0."""

    class OnlyALabel(CRUDUsers[User]):
        """Replaces nothing that says what somebody may do."""

        list_allowed_fields = frozenset({"id"})

    replace_crud_users(OnlyALabel)
    context, bind = Context(session=session, user=admin_user), session.get_bind()
    role = await role_factory(name="bakers")
    user = await crud_users.create(obj_in=registration(JUNIOR, email="first@example.com"), context=context)
    body = registration(JUNIOR, email="second@example.com").model_dump()
    sent: list[str] = []
    counts: dict[str, int] = {}

    def note(_connection: object, _cursor: object, statement: str, *_rest: object) -> None:
        sent.append(statement)

    event.listen(bind, "before_cursor_execute", note)
    try:
        await crud_users.create(obj_in=registration(JUNIOR), context=context)
        counts["create"] = len(sent)
        sent.clear()
        await crud_users.update(entity_id=user.id, obj_in=UserProfileUpdate(name="Renamed"), context=context)
        counts["update"] = len(sent)
        for what, method, path, sending in (
            ("PUT /users/{id}", "put_as", f"users/{user.id}", {"name": "Again"}),
            ("POST /users/", "post_as", "users/", body),
            ("assignment", "post_as", f"roles/{role.id}/users", {"user_id": user.id}),
        ):
            sent.clear()
            answer = await getattr(identity_aware_client, method)(admin_user, f"/api/v1/{path}", json=sending)
            assert answer.status_code == HTTPStatus.OK, answer.text
            counts[what] = len(sent)
    finally:
        event.remove(bind, "before_cursor_execute", note)

    assert counts == STATEMENTS_OF_2_9
