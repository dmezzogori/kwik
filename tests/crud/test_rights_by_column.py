"""
Rights that a column of a user gives, when `permission_names` of the application reads it.

The guard looks at what a write of `crud_users` gives: nobody gives themselves or somebody else what they lack. In these
tests the surname of a user is their level, since kwik's own class has no column that is called so.
"""

import asyncio
import inspect
from annotationlib import Format
from contextlib import suppress
from http import HTTPStatus
from typing import TYPE_CHECKING, Any, Final
from unittest.mock import MagicMock, Mock

import pytest
from sqlalchemy import event, insert, select, update
from sqlalchemy import inspect as sqlalchemy_inspect
from sqlalchemy.exc import InvalidRequestError, SQLAlchemyError
from sqlalchemy.orm import selectinload, with_loader_criteria

from kwik.core.enum import Permissions
from kwik.crud import Context, CRUDUsers, crud_roles, crud_users
from kwik.crud.users import _guarded_writes, _nothing_unloaded
from kwik.exceptions import AccessDeniedError, DuplicatedEntityError, EntityNotFoundError
from kwik.models import UserRole
from kwik.runner import AsyncRunner
from kwik.schemas import UserProfileUpdate, UserRegistration
from kwik.testing import using
from tests.app_models import Permission, Role, User
from tests.crud.models_for_tests import Child, Folder, Note, Parent

if TYPE_CHECKING:
    from collections.abc import AsyncGenerator, Awaitable, Callable, Sequence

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


async def level_after_the_end(session: KwikAsyncSession, user_id: int) -> str | None:
    """Commit, or roll back where SQLAlchemy allows nothing else, which takes the account too, and read the level."""
    try:
        await session.commit()
    except SQLAlchemyError:
        await session.rollback()
    # Past the session, which may not go on even then.
    return await session.bind.scalar(select(User.surname).where(User.id == user_id))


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
        assert (await crud_users.create(obj_in=registration(JUNIOR), context=context)).surname == JUNIOR

    async def test_that_updates_another_account(
        self, session: KwikAsyncSession, staff: dict[str, User], replace_crud_users: ReplaceCRUDUsers
    ) -> None:
        """The guard of the one is none of the other."""

        class WithADeputy(ByLevel):
            async def update(self, *, entity_id: int, obj_in: UserProfileUpdate, context: MaybeUserCtx) -> User:
                if entity_id != staff[OFFICER].id:
                    other = UserProfileUpdate(surname=MANAGER)
                    await self.update(entity_id=staff[OFFICER].id, obj_in=other, context=context)
                return await super().update(entity_id=entity_id, obj_in=obj_in, context=context)

        replace_crud_users(WithADeputy)
        with pytest.raises(AccessDeniedError):
            await set_level(staff[CLERK], staff[JUNIOR], CLERK, session)
        assert (await set_level(staff[MANAGER], staff[JUNIOR], CLERK, session)).surname == CLERK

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
            # Nothing is read after a cancellation.
            await session.refresh(staff[JUNIOR])

    async def test_that_leaves_a_task_behind(
        self, session: KwikAsyncSession, staff: dict[str, User], replace_crud_users: ReplaceCRUDUsers
    ) -> None:
        """What it has started goes on after the call, and has a guard of its own then."""
        over = asyncio.Event()
        left: list[asyncio.Task[User]] = []

        class LeavesATask(ByLevel):
            async def update(self, *, entity_id: int, obj_in: UserProfileUpdate, context: MaybeUserCtx) -> User:
                user = await super().update(entity_id=entity_id, obj_in=obj_in, context=context)
                if not left:
                    left.append(asyncio.create_task(later()))
                return user

        async def later() -> User:
            await over.wait()
            return await set_level(staff[CLERK], staff[JUNIOR], MANAGER, session)

        replace_crud_users(LeavesATask)
        await set_level(staff[CLERK], staff[JUNIOR], CLERK, session)
        over.set()
        with pytest.raises(AccessDeniedError):
            await left[0]

    async def test_that_commits(
        self, session: KwikAsyncSession, staff: dict[str, User], replace_crud_users: ReplaceCRUDUsers
    ) -> None:
        """It gets the error of SQLAlchemy, what it has committed stays, and its objects say what the rows say."""

        class Commits(ByLevel):
            async def update(self, *, entity_id: int, obj_in: UserProfileUpdate, context: MaybeUserCtx) -> User:
                user = await super().update(entity_id=entity_id, obj_in=obj_in, context=context)
                await context.session.commit()
                return user

        replace_crud_users(Commits)
        with pytest.raises(InvalidRequestError, match="closed transaction"):
            await set_level(staff[CLERK], staff[JUNIOR], CLERK, session)

        assert not session.in_transaction()
        assert staff[JUNIOR].surname == CLERK
        assert await level_in_the_database(session, staff[JUNIOR].id) == CLERK

    async def test_that_starts_a_task_for_the_same_account(
        self, session: KwikAsyncSession, staff: dict[str, User], replace_crud_users: ReplaceCRUDUsers
    ) -> None:
        """One that is under way when the call ends is no part of it, and what it writes then gives nobody anything."""
        is_in, is_over = asyncio.Event(), asyncio.Event()
        started: list[asyncio.Task[User]] = []

        class StartsATask(ByLevel):
            async def update(self, *, entity_id: int, obj_in: UserProfileUpdate, context: MaybeUserCtx) -> User:
                user = await super().update(entity_id=entity_id, obj_in=obj_in, context=context)
                if obj_in.name == "Outer":
                    inner = self.update(entity_id=entity_id, obj_in=UserProfileUpdate(name="Inner"), context=context)
                    started.append(asyncio.create_task(inner))
                    await is_in.wait()
                else:
                    is_in.set()
                    await is_over.wait()
                    user.surname = MANAGER
                return user

        replace_crud_users(StartsATask)
        target_id = staff[JUNIOR].id
        context = Context(session=session, user=staff[CLERK])
        with suppress(SQLAlchemyError):
            await crud_users.update(entity_id=target_id, obj_in=UserProfileUpdate(name="Outer"), context=context)
        is_over.set()

        (result,) = await asyncio.gather(*started, return_exceptions=True)

        assert isinstance(result, Exception)
        # The task keeps the variable, and with it neither the session nor the task of the call.
        (call,) = started[0].get_context()[_guarded_writes]
        assert (call.session, call.task) == (None, None)
        assert await level_after_the_end(session, target_id) in {JUNIOR, None}

    async def test_that_waits_for_kwik_in_a_task(
        self, session: KwikAsyncSession, staff: dict[str, User], replace_crud_users: ReplaceCRUDUsers
    ) -> None:
        """What it writes in there has a guard of its own, and a refusal leaves a session that goes on."""

        class InATask(ByLevel):
            async def update(self, *, entity_id: int, obj_in: UserProfileUpdate, context: MaybeUserCtx) -> User:
                given = super().update(entity_id=entity_id, obj_in=obj_in, context=context)
                (user,) = await asyncio.gather(given)
                return user

        replace_crud_users(InATask)
        with pytest.raises(AccessDeniedError):
            await set_level(staff[CLERK], staff[JUNIOR], MANAGER, session)
        assert (await set_level(staff[CLERK], staff[JUNIOR], CLERK, session)).surname == CLERK
        await session.commit()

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


class TestTwoCallsAtOnce:
    """SQLAlchemy does not allow that on one session. A mistake like this gives nobody anything all the same."""

    @pytest.mark.parametrize("second_ends_first", [False, True])
    async def test_for_one_account(
        self,
        session: KwikAsyncSession,
        staff: dict[str, User],
        replace_crud_users: ReplaceCRUDUsers,
        second_ends_first: bool,  # noqa: FBT001
    ) -> None:
        """The second call is not a part of the first one."""
        first_is_in, second_is_in, first_is_over = asyncio.Event(), asyncio.Event(), asyncio.Event()

        class Waits(ByLevel):
            async def update(self, *, entity_id: int, obj_in: UserProfileUpdate, context: MaybeUserCtx) -> User:
                user = await super().update(entity_id=entity_id, obj_in=obj_in, context=context)
                if obj_in.name == "First":
                    first_is_in.set()
                    async with asyncio.timeout(1):
                        await second_is_in.wait()
                else:
                    second_is_in.set()
                    if not second_ends_first:
                        await first_is_over.wait()
                    user.surname = MANAGER
                return user

        replace_crud_users(Waits)
        context, target_id = Context(session=session, user=staff[CLERK]), staff[JUNIOR].id

        async def write(name: str) -> object:
            try:
                return await crud_users.update(
                    entity_id=target_id, obj_in=UserProfileUpdate(name=name), context=context
                )
            finally:
                if name == "First":
                    first_is_over.set()

        async def second() -> object:
            await first_is_in.wait()
            return await write("Second")

        results = await asyncio.gather(write("First"), second(), return_exceptions=True)

        assert any(isinstance(result, Exception) for result in results), results
        assert await level_after_the_end(session, target_id) in {JUNIOR, None}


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

    async def test_a_rule_by_a_column_of_a_role_sees_a_role_written_past_the_session(
        self,
        session: KwikAsyncSession,
        staff: dict[str, User],
        role_factory: RoleFactory,
        replace_crud_users: ReplaceCRUDUsers,
    ) -> None:
        """The session holds the role as it was, and the guard goes by what the statement has written."""
        role = await role_factory(name=CLERK)
        await crud_roles.assign_user(
            role=role, user=staff[JUNIOR], context=Context(session=session, user=staff[MANAGER])
        )

        class ByRole(CRUDUsers[User]):
            select_options = (selectinload(User.roles),)

            async def permission_names(self, *, user: User, context: MaybeUserCtx) -> frozenset[str]:  # noqa: ARG002
                return frozenset(name for each in user.roles for name in LEVELS.get(each.name, ()))

            async def update(self, *, entity_id: int, obj_in: UserProfileUpdate, context: MaybeUserCtx) -> User:
                user = await super().update(entity_id=entity_id, obj_in=obj_in, context=context)
                await context.session.execute(
                    update(Role).where(Role.id == role.id).values(name=MANAGER),
                    execution_options={"synchronize_session": False},
                )
                return user

        replace_crud_users(ByRole)

        with pytest.raises(AccessDeniedError):
            await crud_users.update(
                entity_id=staff[JUNIOR].id,
                obj_in=UserProfileUpdate(name="New"),
                context=Context(session=session, user=staff[CLERK]),
            )

        assert role.name == CLERK
        assert await session.scalar(select(Role.__table__.c.name).where(Role.__table__.c.id == role.id)) == CLERK


class TestAfterARefusal:
    """A caller that goes on has the objects that it had before, with nothing of what was undone."""

    async def test_what_a_statement_had_written(
        self, session: KwikAsyncSession, staff: dict[str, User], replace_crud_users: ReplaceCRUDUsers
    ) -> None:
        """The session did not know of it, and the guard has read it."""

        class Sideways(ByLevel):
            async def update(self, *, entity_id: int, obj_in: UserProfileUpdate, context: MaybeUserCtx) -> User:
                user = await super().update(entity_id=entity_id, obj_in=obj_in, context=context)
                await with_a_statement(context.session, staff[CLERK])
                return user

        replace_crud_users(Sideways)
        caller = staff[CLERK]
        context = Context(session=session, user=caller)
        # As at the beginning of a task: the call begins the transaction.
        await session.commit()

        with pytest.raises(AccessDeniedError):
            await crud_users.update(entity_id=staff[JUNIOR].id, obj_in=UserProfileUpdate(name="New"), context=context)

        assert caller.surname == CLERK
        assert not await crud_users.has_permissions(user=caller, permissions=[WRITE], context=context)

    @pytest.mark.parametrize("error", [AccessDeniedError, LookupError, asyncio.CancelledError])
    async def test_what_the_rule_reads_in_the_objects(
        self,
        session: KwikAsyncSession,
        staff: dict[str, User],
        role_factory: RoleFactory,
        replace_crud_users: ReplaceCRUDUsers,
        error: type[BaseException],
    ) -> None:
        """A role that was refused is in no relationship, also when the block has failed for another reason."""
        bakers = await role_factory(name="bakers", permissions=[WRITE])
        readers = await role_factory(name="readers", permissions=[READ])

        class ByRelationship(CRUDUsers[User]):
            select_options = (selectinload(User.roles).selectinload(Role.permissions),)

            async def permission_names(self, *, user: User, context: MaybeUserCtx) -> frozenset[str]:  # noqa: ARG002
                return frozenset(permission.name for role in user.roles for permission in role.permissions)

        no_user = Context(session=session, user=None)
        await crud_roles.assign_user(
            role=readers, user=staff[CLERK], context=Context(session=session, user=staff[CLERK])
        )
        replace_crud_users(ByRelationship)
        caller = await crud_users.get_if_exist(entity_id=staff[CLERK].id, context=no_user)
        counted = bakers.user_count
        context = Context(session=session, user=caller)

        with pytest.raises(error):  # noqa: PT012 - the block is what is tested
            async with crud_users._rights_kept((caller.id,), context=context):
                await crud_roles.assign_user(role=bakers, user=caller, context=context)
                if error is not AccessDeniedError:
                    raise error

        if error is asyncio.CancelledError:
            # Nothing is sent after a cancellation, so what was read in the block is gone and not read again.
            assert "user_count" in sqlalchemy_inspect(bakers).unloaded
        else:
            assert bakers.user_count == counted
        assert caller.roles == [readers]
        if error is asyncio.CancelledError:
            return
        assert await crud_users.has_permissions(user=caller, permissions=[READ], context=context)
        assert not await crud_users.has_permissions(user=caller, permissions=[WRITE], context=context)

    async def test_what_was_not_loaded_before(
        self, session: KwikAsyncSession, staff: dict[str, User], role_factory: RoleFactory
    ) -> None:
        """It is not loaded afterwards; an object that came into the session meanwhile can be read."""
        role = await role_factory(name="bakers")
        caller, target, other = staff[CLERK], staff[JUNIOR], staff[MANAGER]
        other_id = other.id
        session.expunge(other)
        session.expire(target)
        session.expire(caller, ["roles"])
        found: list[User] = []

        with pytest.raises(AccessDeniedError):  # noqa: PT012 - the block is what is tested
            async with crud_users._rights_kept((caller.id,), context=Context(session=session, user=caller)):
                session.add(UserRole(user_id=caller.id, role_id=role.id, creator_user_id=caller.id))
                await session.refresh(target)
                await session.refresh(caller, ["roles"])
                found.append(await session.get_one(User, other_id))
                for each in (found[0], caller):
                    await session.execute(
                        update(User).where(User.id == each.id).values(surname=MANAGER, name="Changed"),
                        execution_options={"synchronize_session": False},
                    )
                await session.refresh(found[0])

        assert sqlalchemy_inspect(target).expired_attributes >= {"name", "surname"}
        assert "roles" in sqlalchemy_inspect(caller).unloaded
        assert (caller.name, found[0].name) == (f"A {CLERK}", f"A {MANAGER}")

    async def test_what_came_into_the_session_of_a_cancelled_block(
        self, session: KwikAsyncSession, staff: dict[str, User]
    ) -> None:
        """Nothing is sent after a cancellation: such an object is expired, and not read again."""
        caller, other = staff[CLERK], staff[MANAGER]
        other_id = other.id
        session.expunge(other)
        found: list[User] = []

        with pytest.raises(asyncio.CancelledError):  # noqa: PT012 - the block is what is tested
            async with crud_users._rights_kept((caller.id,), context=Context(session=session, user=caller)):
                found.append(await session.get_one(User, other_id))
                raise asyncio.CancelledError

        assert sqlalchemy_inspect(found[0]).expired_attributes >= {"name", "surname"}

    async def test_what_waited_before(self, session: KwikAsyncSession, staff: dict[str, User]) -> None:
        """An object that was added before the call is in the database, and has what it had."""
        parent = Parent(name="Anna")
        child = Child(name="Eva", parent=parent)
        session.add(child)

        with pytest.raises(AccessDeniedError):
            await set_level(staff[CLERK], staff[JUNIOR], MANAGER, session)

        assert child.parent is parent
        assert await session.scalar(select(Child.name).where(Child.parent_id == parent.id)) == "Eva"

    async def test_a_collection_with_keys(self, session: KwikAsyncSession, staff: dict[str, User]) -> None:
        """A relationship of the application may be a dict, and the reads of the guard unload it as well."""
        parent = Parent(name="Anna")
        child = Child(name="Eva", parent=parent)
        session.add_all([parent, child])
        await session.flush()
        await session.refresh(parent, ["children_by_name"])
        by_name = {"Eva": child}
        loads = selectinload(Parent.children)

        with pytest.raises(AccessDeniedError):  # noqa: PT012 - the block is what is tested
            async with crud_users._rights_kept(
                (staff[JUNIOR].id,), context=Context(session=session, user=staff[CLERK])
            ):
                await session.delete(child)
                await session.flush()
                await session.refresh(parent, ["children_by_name"])
                staff[JUNIOR].surname = MANAGER
        assert parent.children_by_name == by_name

        with _nothing_unloaded(session):
            await session.scalars(select(Parent).options(loads).execution_options(populate_existing=True))
            assert "children_by_name" in sqlalchemy_inspect(parent).unloaded
        assert parent.children_by_name == by_name

    async def test_what_a_changed_object_had_loaded(
        self, session: KwikAsyncSession, staff: dict[str, User], role_factory: RoleFactory, admin_context: UserCtx
    ) -> None:
        """Its relationships are there as well, and a list that was changed is as it was."""
        bakers, millers = [await role_factory(name=name) for name in ("bakers", "millers")]
        target = staff[JUNIOR]
        await crud_roles.assign_user(role=bakers, user=target, context=admin_context)
        await session.refresh(target, ["roles"])

        with pytest.raises(AccessDeniedError):  # noqa: PT012 - the block is what is tested
            async with crud_users._rights_kept((target.id,), context=Context(session=session, user=staff[CLERK])):
                target.roles.remove(bakers)
                target.roles.append(millers)
                target.surname = MANAGER

        assert (target.surname, target.roles) == (JUNIOR, [bakers])
        assert not session.dirty
        await session.commit()
        assert await crud_users.get_roles(user=target, context=admin_context) == [bakers]


class TestRelationshipsThatAreNoList:
    """A session may hold an object whose relationship only notes that something was added to it."""

    @pytest.mark.parametrize("when", ["before the call", "in the call"])
    @pytest.mark.parametrize("relationship", ["notes", "drafts"])
    async def test_a_write_and_a_refusal(
        self,
        session: KwikAsyncSession,
        staff: dict[str, User],
        replace_crud_users: ReplaceCRUDUsers,
        relationship: str,
        when: str,
    ) -> None:
        """Both are as without it, and the notes are those of the write that went through."""
        folder = Folder(name="Letters")
        session.add(folder)
        await session.flush()

        class AddsANote(ByLevel):
            async def update(self, *, entity_id: int, obj_in: UserProfileUpdate, context: MaybeUserCtx) -> User:
                if when == "in the call":
                    getattr(folder, relationship).add(Note())
                return await super().update(entity_id=entity_id, obj_in=obj_in, context=context)

        replace_crud_users(AddsANote)
        if when == "before the call":
            getattr(folder, relationship).add(Note())

        assert (await set_level(staff[CLERK], staff[JUNIOR], CLERK, session)).surname == CLERK
        with pytest.raises(AccessDeniedError):
            await set_level(staff[CLERK], staff[JUNIOR], MANAGER, session)

        assert folder.name == "Letters"
        assert staff[JUNIOR].surname == CLERK
        await session.commit()
        assert len((await session.scalars(select(Note))).all()) == 1

    @pytest.mark.parametrize("relationship", ["folder", "folders"])
    async def test_objects_that_compare_themselves(
        self, session: KwikAsyncSession, staff: dict[str, User], relationship: str
    ) -> None:
        """Their class may read there what is not loaded, so which object it is decides."""
        letters, bills = Folder(name="Letters"), Folder(name="Bills")
        note = Note(folder=letters)
        session.add_all([note, bills])
        await session.flush()
        await session.refresh(note, [relationship])
        session.expire(letters)

        with pytest.raises(LookupError):  # noqa: PT012 - the block is what is tested
            async with crud_users._rights_kept((), context=Context(session=session, user=staff[CLERK])):
                await session.execute(
                    update(Note).values(folder_id=bills.id), execution_options={"synchronize_session": False}
                )
                await session.refresh(note, ["folder_id"])
                await session.refresh(note, [relationship])
                assert getattr(note, relationship) in (bills, [bills])
                raise LookupError

        # Not with the value of the tuple, which would compare the folders.
        found = getattr(note, relationship)
        assert (found if relationship == "folder" else found[0]) is letters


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


class TestAnotherObject:
    """An application has one rule, that of the object in use, whichever object writes."""

    class ForImports(CRUDUsers[User]):
        """Beside the class that kwik has got, and without a rule."""

    class ForEverybody(CRUDUsers[User]):
        """It says of everybody that they may do everything."""

        async def permission_names(self, *, user: User, context: MaybeUserCtx) -> frozenset[str]:  # noqa: ARG002
            """Return all that there is."""
            return frozenset(LEVELS[MANAGER] | ADMINISTRATION)

    @pytest.mark.parametrize("kind", [CRUDUsers[User], ForImports, ForEverybody])
    async def test_it_asks_the_rule_in_use(
        self, session: KwikAsyncSession, staff: dict[str, User], kind: type[CRUDUsers[User]]
    ) -> None:
        """Each of the four methods refuses what the caller lacks by that rule, and lets the rest pass."""
        users, context, target = kind(), Context(session=session, user=staff[CLERK]), staff[JUNIOR].id

        async def write_each(level: str) -> AsyncGenerator[Awaitable[User]]:
            values = registration(level, email="values@example.com").model_dump(exclude={"password"})
            yield users.update(entity_id=target, obj_in=UserProfileUpdate(surname=level), context=context)
            yield users.update_from_values(entity_id=target, values={"surname": level}, context=context)
            yield users.create(obj_in=registration(level), context=context)
            yield users.create_from_values(values=values, context=context)

        async for write in write_each(MANAGER):
            with pytest.raises(AccessDeniedError):
                await write
        async for write in write_each(CLERK):
            assert (await write).surname == CLERK

    async def test_its_own_rule_counts_where_the_one_in_use_has_none(
        self, session: KwikAsyncSession, staff: dict[str, User]
    ) -> None:
        """As for an object that a test or a script makes itself, and gives to nobody."""
        context, sent = Context(session=session, user=staff[CLERK]), UserProfileUpdate(surname=MANAGER)

        with using(crud_users=CRUDUsers[User]()):
            with pytest.raises(AccessDeniedError):
                await ByLevel().update(entity_id=staff[JUNIOR].id, obj_in=sent, context=context)
            updated = await self.ForImports().update(entity_id=staff[JUNIOR].id, obj_in=sent, context=context)

        assert updated.surname == MANAGER

    @pytest.mark.parametrize("mock", [Mock, MagicMock])
    async def test_a_mock_in_use_has_no_rule(
        self, session: KwikAsyncSession, staff: dict[str, User], mock: type[Mock]
    ) -> None:
        """Whatever it answers when it is asked, a real object goes by its own rule beside it."""
        context, sent = Context(session=session, user=staff[CLERK]), UserProfileUpdate(surname=MANAGER)

        with using(crud_users=mock(spec=CRUDUsers)):
            with pytest.raises(AccessDeniedError):
                await ByLevel().update(entity_id=staff[JUNIOR].id, obj_in=sent, context=context)
            updated = await self.ForImports().update(entity_id=staff[JUNIOR].id, obj_in=sent, context=context)

        assert updated.surname == MANAGER

    async def test_a_method_in_use_that_writes_through_it(
        self, session: KwikAsyncSession, staff: dict[str, User], replace_crud_users: ReplaceCRUDUsers
    ) -> None:
        """Both are one call for the same account, which is looked at when all is written."""
        imports = self.ForImports()

        class HandsOver(ByLevel):
            async def update(self, *, entity_id: int, obj_in: UserProfileUpdate, context: MaybeUserCtx) -> User:
                await imports.update(entity_id=entity_id, obj_in=UserProfileUpdate(surname=MANAGER), context=context)
                return await super().update(entity_id=entity_id, obj_in=obj_in, context=context)

        replace_crud_users(HandsOver)

        assert (await set_level(staff[CLERK], staff[JUNIOR], CLERK, session)).surname == CLERK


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
# It sent no savepoint for these two, which now raise an error for an email that somebody has: two statements less each.
STATEMENTS_WITH_A_SAVEPOINT: Final = {"create_from_values": 4, "update_from_values": 4}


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
        sent.clear()
        row = {"name": "New", "surname": JUNIOR, "email": "third@example.com", "hashed_password": "x"}
        await crud_users.create_from_values(values=row, context=context)
        counts["create_from_values"] = len(sent)
        sent.clear()
        await crud_users.update_from_values(entity_id=user.id, values={"name": "Value"}, context=context)
        counts["update_from_values"] = len(sent)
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

    assert counts == STATEMENTS_OF_2_9 | STATEMENTS_WITH_A_SAVEPOINT
