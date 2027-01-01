"""
What happens to an account while its new password is hashed, on connections of their own and with real commits.

Hashing takes long. The row is written only if it is still there and as the method has found it: nobody gets an account
back that was deleted or deactivated meanwhile, and a password that was right before is no reason to replace a new one.
"""

import asyncio
from contextlib import nullcontext
from http import HTTPStatus
from typing import TYPE_CHECKING

import pytest
from sqlalchemy import Update, delete, event, insert, select, text, update
from sqlalchemy.ext.asyncio import AsyncSession, async_scoped_session
from sqlalchemy.orm import lazyload, object_session, selectinload

import kwik.api.endpoints.users as users_endpoints
import kwik.crud.users as users_module
from kwik.crud import Context, CRUDUsers, crud_users
from kwik.database import KwikAsyncSession, after_commit
from kwik.exceptions import AuthenticationFailedError, InactiveUserError, UserNotFoundError
from kwik.exceptions.base import TokenValidationError
from kwik.models import UserRole
from kwik.schemas import UserPasswordChange, UserProfileUpdate
from kwik.security import (
    generate_password_reset_token,
    get_password_hash,
    hash_password,
    verify_password,
    verify_password_reset_token,
)
from kwik.testing import IdentityAwareTestClient
from kwik.testing.query_counting import captured_statements
from tests.app_models import Role, User
from tests.crud.models_for_tests import Bookmark, Reader
from tests.shared import marker_name

if TYPE_CHECKING:
    from collections.abc import Awaitable, Callable
    from contextlib import AbstractContextManager
    from types import ModuleType

    from sqlalchemy import Engine
    from sqlalchemy.ext.asyncio import async_sessionmaker
    from sqlalchemy.orm import Session
    from sqlalchemy.sql.dml import UpdateBase

    from kwik.crud import NoUserCtx
    from kwik.settings import BaseKwikSettings
    from kwik.testing.client import KwikClient
    from tests.shared import ReplaceCRUDUsers

    type Sessions = async_sessionmaker[KwikAsyncSession]
    type Change = Callable[[User, str, NoUserCtx], Awaitable[User]]

API = "/api/v1"
RESET_PATH = f"{API}/login/reset-password"
# The one that the seed gives to `regular_user`.
OLD_PASSWORD = "regularpassword123"
NEW_PASSWORD = "the-password-of-later"
OTHER_PASSWORD = "the-password-of-meanwhile"
LAST_PASSWORD = "the-password-of-the-end"
NEW_EMAIL = "moved@example.com"
NEW_SURNAME = "Renamed"
FAILURE = "failed on purpose"
TWO_REQUESTS = 2
# Only ends a test whose requests wait for each other.
MEETING_TIMEOUT = 30.0
# A rule against passwords that were used before, in its simplest form.
REFUSE_THE_SAME = text("""
    CREATE FUNCTION refuse_the_same() RETURNS trigger LANGUAGE plpgsql AS $$
    BEGIN
        IF NEW.hashed_password = OLD.hashed_password THEN RAISE EXCEPTION 'used before'; END IF;
        RETURN NEW;
    END $$
""")
BEFORE_A_PASSWORD = text(
    "CREATE TRIGGER before_a_password BEFORE UPDATE OF hashed_password ON users "
    "FOR EACH ROW EXECUTE FUNCTION refuse_the_same()"
)

# Each gives the user the password.
CHANGES: dict[str, Change] = {
    "change_password": lambda user, password, context: crud_users.change_password(
        user_id=user.id, obj_in=UserPasswordChange(old_password=OLD_PASSWORD, new_password=password), context=context
    ),
    "reset_password": lambda user, password, context: crud_users.reset_password(
        email=user.email, password=password, context=context
    ),
    "admin_reset_password": lambda user, password, context: crud_users.admin_reset_password(
        user_id=user.id, password=password, context=context
    ),
}
RESETS = ("reset_password", "admin_reset_password")


@pytest.fixture
def sessions(concurrent_client: KwikClient) -> Sessions:
    """Return the factory of sessions on the database of the test."""
    return concurrent_client.app.state.SessionLocal


def meanwhile(
    monkeypatch: pytest.MonkeyPatch,
    act: Callable[[], Awaitable[None]],
    module: ModuleType = users_module,
    name: str = "hash_password",
) -> None:
    """Run `act` once, when `module` next hashes a password, or checks one with the `name` of that function."""
    real = getattr(module, name)

    async def and_act(*args: str) -> object:
        monkeypatch.setattr(module, name, real)
        await act()
        return await real(*args)

    monkeypatch.setattr(module, name, and_act)


async def write(sessions: Sessions, statement: UpdateBase) -> None:
    """Commit a statement in a session of its own."""
    async with sessions.begin() as session:
        await session.execute(statement)


async def set_password(sessions: Sessions, user: User, password: str) -> None:
    """Commit another password for the user."""
    hashed_password = await hash_password(password)
    await write(sessions, update(User).where(User.id == user.id).values(hashed_password=hashed_password))


async def stored(sessions: Sessions, user: User) -> User | None:
    """Return the user as the database has it."""
    async with sessions() as session:
        return await session.get(User, user.id)


def deactivate_meanwhile(monkeypatch: pytest.MonkeyPatch, sessions: Sessions, user: User) -> None:
    """Deactivate the user while the next password is hashed, so that each method refuses."""
    statement = update(User).where(User.id == user.id).values(is_active=False)
    meanwhile(monkeypatch, lambda: write(sessions, statement))


def refusal_if(*, refused: bool) -> AbstractContextManager[object]:
    """Return a block that has to end with the refusal of a method, or without an error."""
    return pytest.raises((AuthenticationFailedError, InactiveUserError)) if refused else nullcontext()


@pytest.mark.parametrize("begun", [False, True])
@pytest.mark.parametrize("name", CHANGES)
async def test_a_user_who_is_deleted_meanwhile_stays_deleted(
    sessions: Sessions, regular_user: User, monkeypatch: pytest.MonkeyPatch, name: str, *, begun: bool
) -> None:
    """The method answers as for a user who was not there from the beginning."""
    meanwhile(monkeypatch, lambda: write(sessions, delete(User).where(User.id == regular_user.id)))

    with pytest.raises(UserNotFoundError):
        async with sessions.begin() if begun else sessions() as session:
            await CHANGES[name](regular_user, NEW_PASSWORD, Context(session=session, user=None))

    assert await stored(sessions, regular_user) is None


@pytest.mark.parametrize("begun", [False, True])
@pytest.mark.parametrize(
    ("name", "refusal"),
    [
        # The answer to an inactive account with the right password, which does not tell that it is inactive.
        ("change_password", AuthenticationFailedError),
        ("reset_password", InactiveUserError),
        ("admin_reset_password", InactiveUserError),
    ],
)
async def test_a_user_who_is_deactivated_meanwhile_gets_no_password(  # noqa: PLR0913
    sessions: Sessions,
    regular_user: User,
    monkeypatch: pytest.MonkeyPatch,
    name: str,
    refusal: type[Exception],
    *,
    begun: bool,
) -> None:
    """The account stays as whoever deactivated it has left it."""
    meanwhile(
        monkeypatch,
        lambda: write(sessions, update(User).where(User.id == regular_user.id).values(is_active=False)),
    )

    with pytest.raises(refusal):
        async with sessions.begin() if begun else sessions() as session:
            await CHANGES[name](regular_user, NEW_PASSWORD, Context(session=session, user=None))

    after = await stored(sessions, regular_user)
    assert not after.is_active
    assert after.hashed_password == regular_user.hashed_password


@pytest.mark.parametrize("begun", [False, True])
async def test_a_change_needs_the_password_of_now(
    sessions: Sessions, regular_user: User, monkeypatch: pytest.MonkeyPatch, *, begun: bool
) -> None:
    """The old password was right when it was checked, but it is no longer when the new one would be written."""
    meanwhile(monkeypatch, lambda: set_password(sessions, regular_user, OTHER_PASSWORD))

    with pytest.raises(AuthenticationFailedError):
        async with sessions.begin() if begun else sessions() as session:
            await CHANGES["change_password"](regular_user, NEW_PASSWORD, Context(session=session, user=None))

    assert verify_password(OTHER_PASSWORD, (await stored(sessions, regular_user)).hashed_password)


async def test_of_two_changes_at_the_same_time_one_counts(
    concurrent_client: KwikClient, sessions: Sessions, regular_user: User, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Both have checked the old password. The one that writes later waits for the other, and is then refused."""
    checked = asyncio.Barrier(TWO_REQUESTS)

    async def hash_together(password: str) -> str:
        async with asyncio.timeout(MEETING_TIMEOUT):
            await checked.wait()
        return await hash_password(password)

    monkeypatch.setattr(users_module, "hash_password", hash_together)
    users = IdentityAwareTestClient(concurrent_client)
    passwords = (NEW_PASSWORD, OTHER_PASSWORD)

    responses = await asyncio.gather(
        *(
            users.put_as(
                regular_user,
                f"{API}/users/me/password",
                json={"old_password": OLD_PASSWORD, "new_password": password},
            )
            for password in passwords
        )
    )

    by_status = {response.status_code: password for response, password in zip(responses, passwords, strict=True)}
    assert by_status.keys() == {HTTPStatus.OK, HTTPStatus.UNAUTHORIZED}
    assert verify_password(by_status[HTTPStatus.OK], (await stored(sessions, regular_user)).hashed_password)


@pytest.mark.parametrize("name", RESETS)
async def test_a_reset_replaces_whatever_password_there_is(
    sessions: Sessions, regular_user: User, monkeypatch: pytest.MonkeyPatch, name: str
) -> None:
    """It depends on no old password. An administrator who locks somebody out must not lose against them."""
    meanwhile(monkeypatch, lambda: set_password(sessions, regular_user, OTHER_PASSWORD))

    async with sessions.begin() as session:
        await CHANGES[name](regular_user, NEW_PASSWORD, Context(session=session, user=None))

    assert verify_password(NEW_PASSWORD, (await stored(sessions, regular_user)).hashed_password)


def reset_token(user: User, settings: BaseKwikSettings, password: str = OLD_PASSWORD) -> str:
    """Return a token to reset the password of the user, for the time that it is `password`."""
    # The hash in the database, since bcrypt has one salt in tests.
    return generate_password_reset_token(email=user.email, settings=settings, password_hash=get_password_hash(password))


@pytest.mark.parametrize("name", RESETS)
async def test_a_reset_token_is_for_the_password_that_it_was_made_for(
    sessions: Sessions, regular_user: User, settings: BaseKwikSettings, name: str
) -> None:
    """A change after the check of the token ends it as one before the check does, however often a reset is tried."""
    async with sessions() as session:
        context = Context(session=session, user=None)
        token = reset_token(regular_user, settings)
        assert await verify_password_reset_token(token, settings=settings, context=context) == regular_user.email
        await set_password(sessions, regular_user, OTHER_PASSWORD)

        for _ in range(TWO_REQUESTS):
            with pytest.raises(TokenValidationError):
                await CHANGES[name](regular_user, NEW_PASSWORD, context)
            await session.rollback()
        assert verify_password(OTHER_PASSWORD, (await stored(sessions, regular_user)).hashed_password)

        token = reset_token(regular_user, settings, OTHER_PASSWORD)
        assert await verify_password_reset_token(token, settings=settings, context=context) == regular_user.email
        await CHANGES[name](regular_user, NEW_PASSWORD, context)
        await session.commit()

    assert verify_password(NEW_PASSWORD, (await stored(sessions, regular_user)).hashed_password)


@pytest.mark.parametrize("name", RESETS)
@pytest.mark.parametrize("reason", ["a change in the session", "the refusal of the token"])
async def test_a_reset_without_a_token_needs_none(
    sessions: Sessions, regular_user: User, settings: BaseKwikSettings, name: str, reason: str
) -> None:
    """A token that was checked before in the same session, as in a script or a test, has nothing to do with it."""
    async with sessions() as session:
        context = Context(session=session, user=None)
        token = reset_token(regular_user, settings)
        assert await verify_password_reset_token(token, settings=settings, context=context) == regular_user.email
        if reason == "a change in the session":
            await CHANGES["change_password"](regular_user, OTHER_PASSWORD, context)
            await session.commit()
            await set_password(sessions, regular_user, LAST_PASSWORD)
        else:
            await set_password(sessions, regular_user, OTHER_PASSWORD)
            assert await verify_password_reset_token(token, settings=settings, context=context) is None

        await CHANGES[name](regular_user, NEW_PASSWORD, context)
        await session.commit()

    assert verify_password(NEW_PASSWORD, (await stored(sessions, regular_user)).hashed_password)


@pytest.mark.parametrize("name", RESETS)
async def test_a_password_for_somebody_else_leaves_the_token_what_it_is(
    sessions: Sessions, regular_user: User, admin_user: User, settings: BaseKwikSettings, name: str
) -> None:
    """A token stays one for the password that it was made for, whoever gets one meanwhile in the same session."""
    async with sessions() as session:
        context = Context(session=session, user=None)
        token = reset_token(regular_user, settings)
        assert await verify_password_reset_token(token, settings=settings, context=context) == regular_user.email
        await CHANGES[name](admin_user, OTHER_PASSWORD, context)
        await session.commit()
        await set_password(sessions, regular_user, LAST_PASSWORD)

        with pytest.raises(TokenValidationError):
            await CHANGES[name](regular_user, NEW_PASSWORD, context)

    assert verify_password(LAST_PASSWORD, (await stored(sessions, regular_user)).hashed_password)


async def test_a_reset_token_works_once_also_at_the_same_time(
    concurrent_client: KwikClient,
    sessions: Sessions,
    regular_user: User,
    settings: BaseKwikSettings,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """The second request is told what it would be told a moment later."""
    checked = asyncio.Barrier(TWO_REQUESTS)

    async def hash_together(password: str) -> str:
        async with asyncio.timeout(MEETING_TIMEOUT):
            await checked.wait()
        return await hash_password(password)

    monkeypatch.setattr(users_module, "hash_password", hash_together)
    token = generate_password_reset_token(
        email=regular_user.email, settings=settings, password_hash=regular_user.hashed_password
    )
    passwords = (NEW_PASSWORD, OTHER_PASSWORD)

    responses = await asyncio.gather(
        *(concurrent_client.post(RESET_PATH, json={"token": token, "password": password}) for password in passwords)
    )

    by_status = {response.status_code: password for response, password in zip(responses, passwords, strict=True)}
    assert by_status.keys() == {HTTPStatus.OK, HTTPStatus.BAD_REQUEST}
    assert verify_password(by_status[HTTPStatus.OK], (await stored(sessions, regular_user)).hashed_password)


@pytest.mark.parametrize("change", [{"hashed_password": "another hash"}, {"is_active": False}])
async def test_the_email_changes_only_with_the_password_of_now(
    concurrent_client: KwikClient,
    sessions: Sessions,
    regular_user: User,
    monkeypatch: pytest.MonkeyPatch,
    change: dict[str, object],
) -> None:
    """The email is where a reset of the password goes, so it needs what a change of the password needs."""
    meanwhile(
        monkeypatch,
        lambda: write(sessions, update(User).where(User.id == regular_user.id).values(change)),
        users_endpoints,
        "check_password",
    )

    response = await IdentityAwareTestClient(concurrent_client).put_as(
        regular_user, f"{API}/users/me", json={"email": NEW_EMAIL, "current_password": OLD_PASSWORD}
    )

    assert response.status_code == HTTPStatus.FORBIDDEN
    assert (await stored(sessions, regular_user)).email == regular_user.email


@pytest.mark.parametrize("name", RESETS)
async def test_a_class_may_give_inactive_users_a_password(
    sessions: Sessions, regular_user: User, monkeypatch: pytest.MonkeyPatch, name: str
) -> None:
    """Somebody who was inactive from the beginning was not deactivated meanwhile."""
    monkeypatch.setattr(CRUDUsers, "is_active", staticmethod(lambda user: user))
    await write(sessions, update(User).where(User.id == regular_user.id).values(is_active=False))

    async with sessions.begin() as session:
        await CHANGES[name](regular_user, NEW_PASSWORD, Context(session=session, user=None))

    after = await stored(sessions, regular_user)
    assert not after.is_active
    assert verify_password(NEW_PASSWORD, after.hashed_password)


class _StatementCRUDUsers(CRUDUsers):
    """A class that updates a user with a statement, and no flush."""

    async def update(self, *, entity_id: int, obj_in: UserProfileUpdate, context: NoUserCtx) -> User:
        """Send the statement and read the user again."""
        changes = obj_in.model_dump(exclude_unset=True)
        await context.session.execute(update(User).where(User.id == entity_id).values(changes))
        return await self.get_if_exist(entity_id=entity_id, context=context)


@pytest.mark.parametrize(("change", "status"), [({}, HTTPStatus.OK), ({"is_active": False}, HTTPStatus.FORBIDDEN)])
async def test_the_email_is_checked_before_a_replaced_method_writes(  # noqa: PLR0913, PLR0917
    concurrent_client: KwikClient,
    sessions: Sessions,
    regular_user: User,
    monkeypatch: pytest.MonkeyPatch,
    replace_crud_users: ReplaceCRUDUsers,
    change: dict[str, object],
    status: HTTPStatus,
) -> None:
    """Whatever way it writes."""
    replace_crud_users(_StatementCRUDUsers)
    if change:
        statement = update(User).where(User.id == regular_user.id).values(change)
        meanwhile(monkeypatch, lambda: write(sessions, statement), users_endpoints, "check_password")

    response = await IdentityAwareTestClient(concurrent_client).put_as(
        regular_user, f"{API}/users/me", json={"email": NEW_EMAIL, "current_password": OLD_PASSWORD}
    )

    assert response.status_code == status
    is_changed = (await stored(sessions, regular_user)).email == NEW_EMAIL
    assert is_changed is (status == HTTPStatus.OK)


async def test_pending_changes_of_the_caller_are_written_too(
    concurrent_client: KwikClient, sessions: Sessions, regular_user: User
) -> None:
    """Also those of a session that does not flush by itself, as when a reset comes with the activation."""
    await write(sessions, update(User).where(User.id == regular_user.id).values(is_active=False))

    async with AsyncSession(concurrent_client.app.state.SessionLocal.kw["bind"], autoflush=False) as session:
        user = await session.get(User, regular_user.id)
        user.is_active = True
        user.surname = NEW_SURNAME
        await CHANGES["admin_reset_password"](regular_user, NEW_PASSWORD, Context(session=session, user=None))
        await session.commit()

    after = await stored(sessions, regular_user)
    assert (after.is_active, after.surname) == (True, NEW_SURNAME)
    assert verify_password(NEW_PASSWORD, after.hashed_password)


@pytest.mark.parametrize("name", CHANGES)
async def test_what_the_caller_has_written_before_a_refusal_is_kept(
    sessions: Sessions, regular_user: User, monkeypatch: pytest.MonkeyPatch, name: str
) -> None:
    """Also what a listener adds for it, while nothing is announced for the password that was refused."""
    deactivate_meanwhile(monkeypatch, sessions, regular_user)
    names = [marker_name(), marker_name()]
    announced: list[str] = []

    def follow(session: Session, _flush_context: object) -> None:
        if any(isinstance(one, Role) and one.name == names[0] for one in session.new):
            session.add(Role(name=names[1], is_active=True, creator_user_id=regular_user.id))

    def announce(session: Session, _flush_context: object, _instances: object) -> None:
        if any(isinstance(one, User) and session.is_modified(one) for one in session.dirty):
            after_commit(session, announced.append, "the password was changed")

    async with sessions() as session:
        event.listen(session.sync_session, "after_flush", follow)
        event.listen(session.sync_session, "before_flush", announce)
        session.add(Role(name=names[0], is_active=True, creator_user_id=regular_user.id))
        with pytest.raises((AuthenticationFailedError, InactiveUserError)):
            await CHANGES[name](regular_user, NEW_PASSWORD, Context(session=session, user=None))
        await session.commit()
        assert announced == []
        assert set(await session.scalars(select(Role.name).where(Role.name.in_(names)))) == set(names)


@pytest.mark.parametrize("name", CHANGES)
@pytest.mark.parametrize("refused", [False, True])
async def test_a_listener_of_the_update_hears_once_of_a_password(
    sessions: Sessions, regular_user: User, monkeypatch: pytest.MonkeyPatch, name: str, *, refused: bool
) -> None:
    """SQLAlchemy calls it for objects without changes too: after a refusal it has to ask, or it writes what it sets."""
    if refused:
        deactivate_meanwhile(monkeypatch, sessions, regular_user)
    changed: list[bool] = []

    def stamp(_mapper: object, _connection: object, user: User) -> None:
        changed.append(object_session(user).is_modified(user))
        if changed[-1]:
            user.surname = NEW_SURNAME

    event.listen(User, "before_update", stamp)
    try:
        async with sessions() as session:
            with refusal_if(refused=refused):
                await CHANGES[name](regular_user, NEW_PASSWORD, Context(session=session, user=None))
            await session.commit()
    finally:
        event.remove(User, "before_update", stamp)

    assert changed == [not refused]
    assert (await stored(sessions, regular_user)).surname == (regular_user.surname if refused else NEW_SURNAME)


@pytest.mark.parametrize("name", CHANGES)
@pytest.mark.parametrize("refused", [False, True])
@pytest.mark.parametrize("of_the_class", [False, True])
async def test_what_a_listener_sets_on_the_user_is_written_once(  # noqa: PLR0913
    sessions: Sessions,
    regular_user: User,
    monkeypatch: pytest.MonkeyPatch,
    name: str,
    *,
    refused: bool,
    of_the_class: bool,
) -> None:
    """One that sets something on each object of a flush: with the password, or with what comes after a refusal."""
    if refused:
        deactivate_meanwhile(monkeypatch, sessions, regular_user)

    def stamp(session: Session, _flush_context: object, _instances: object) -> None:
        for one in session.dirty:
            one.surname = NEW_SURNAME

    async with sessions() as session:
        target = KwikAsyncSession.sync_session_class if of_the_class else session.sync_session
        event.listen(target, "before_flush", stamp)
        try:
            await session.connection()
            with captured_statements(session.get_bind()) as statements:
                with refusal_if(refused=refused):
                    await CHANGES[name](regular_user, NEW_PASSWORD, Context(session=session, user=None))
                await session.commit()
        finally:
            event.remove(target, "before_flush", stamp)

    stamped = [one for one in statements if one.startswith("UPDATE users SET surname")]
    assert len(stamped) == 1
    assert ("hashed_password" in stamped[0]) is not refused
    after = await stored(sessions, regular_user)
    assert after.surname == NEW_SURNAME
    assert verify_password(OLD_PASSWORD if refused else NEW_PASSWORD, after.hashed_password)


@pytest.mark.parametrize("name", CHANGES)
async def test_the_error_of_a_listener_ends_the_change(sessions: Sessions, regular_user: User, name: str) -> None:
    """The caller gets it, and may commit and try again."""

    def fail(_session: Session, _flush_context: object, _instances: object) -> None:
        raise LookupError(FAILURE)

    async with sessions() as session:
        context = Context(session=session, user=None)
        event.listen(session.sync_session, "before_flush", fail)
        with pytest.raises(LookupError, match=FAILURE):
            await CHANGES[name](regular_user, NEW_PASSWORD, context)
        event.remove(session.sync_session, "before_flush", fail)
        await session.commit()
        assert verify_password(OLD_PASSWORD, (await stored(sessions, regular_user)).hashed_password)

        await CHANGES[name](regular_user, NEW_PASSWORD, context)
        await session.commit()

    assert verify_password(NEW_PASSWORD, (await stored(sessions, regular_user)).hashed_password)


@pytest.mark.parametrize("name", CHANGES)
async def test_a_session_that_rolls_back_after_an_error_of_a_flush(
    sessions: Sessions, regular_user: User, name: str
) -> None:
    """The end of the flush that locks the row is none: the work of the caller stays, and so does the lock."""
    rolled_back: list[Exception] = []

    class CarefulSession(KwikAsyncSession.sync_session_class):
        def flush(self, objects: object = None) -> None:
            try:
                super().flush(objects)
            except Exception as error:
                rolled_back.append(error)
                self.rollback()
                raise

    async with sessions() as plain:
        bind = plain.bind
    role = marker_name()
    async with KwikAsyncSession(bind, sync_session_class=CarefulSession, expire_on_commit=False) as session:
        session.add(Role(name=role, is_active=True, creator_user_id=regular_user.id))
        await CHANGES[name](regular_user, NEW_PASSWORD, Context(session=session, user=None))
        await session.commit()

    assert rolled_back == []
    async with sessions() as session:
        assert await session.scalar(select(Role.id).where(Role.name == role)) is not None
    assert verify_password(NEW_PASSWORD, (await stored(sessions, regular_user)).hashed_password)


@pytest.mark.parametrize("name", CHANGES)
async def test_the_loader_options_of_the_user_go_on(sessions: Sessions, regular_user: User, name: str) -> None:
    """A user that was selected with `lazyload` loads its roles on request after the change too."""
    async with sessions() as session:
        statement = select(User).where(User.id == regular_user.id).options(lazyload(User.roles))
        user = (await session.scalars(statement)).one()

        await CHANGES[name](regular_user, NEW_PASSWORD, Context(session=session, user=None))

        assert await user.awaitable_attrs.roles == []


@pytest.mark.filterwarnings("ignore:Object of type <Bookmark> not in session")
@pytest.mark.parametrize("refused", [False, True])
async def test_a_change_saves_nothing_that_was_not_added(
    sessions: Sessions, regular_user: User, monkeypatch: pytest.MonkeyPatch, *, refused: bool
) -> None:
    """An object that only a relationship of the user has stays outside of the session."""
    # As in an application whose class for `crud_users` reads its own model.
    monkeypatch.setattr(crud_users, "model", Reader)
    await write(sessions, insert(Reader.__table__).values(id=regular_user.id))
    if refused:
        deactivate_meanwhile(monkeypatch, sessions, regular_user)

    async with sessions() as session:
        reader = (await session.scalars(select(Reader).options(selectinload(Reader.bookmarks)))).one()
        draft = Bookmark(page=1, reader=reader)
        with refusal_if(refused=refused):
            changed = await CHANGES["change_password"](regular_user, NEW_PASSWORD, Context(session=session, user=None))
            assert changed is reader
        await session.commit()

        assert draft not in session
        assert (await session.scalars(select(Bookmark))).all() == []


@pytest.mark.parametrize("name", ["change_password", "admin_reset_password"])
async def test_a_user_of_a_class_of_its_own(
    sessions: Sessions, regular_user: User, monkeypatch: pytest.MonkeyPatch, name: str
) -> None:
    """The session reads no second object for the same row."""
    monkeypatch.setattr(crud_users, "model", Reader)
    await write(sessions, insert(Reader.__table__).values(id=regular_user.id))
    flushed: list[set[object]] = []

    def note(session: Session, _flush_context: object, _instances: object) -> None:
        flushed.append(set(session.dirty))

    async with sessions() as session:
        event.listen(session.sync_session, "before_flush", note)
        changed = await CHANGES[name](regular_user, NEW_PASSWORD, Context(session=session, user=None))
        await session.commit()

    assert isinstance(changed, Reader)
    assert set().union(*flushed) == {changed}
    assert verify_password(NEW_PASSWORD, (await stored(sessions, regular_user)).hashed_password)


@pytest.mark.parametrize("written", [(), (Update,)], ids=["flushes", "flushes and updates"])
@pytest.mark.parametrize("name", CHANGES)
async def test_a_session_that_reads_from_a_replica(
    sessions: Sessions, regular_user: User, name: str, written: tuple[type[UpdateBase], ...]
) -> None:
    """The row is locked where the flush then writes it, also when nothing but a flush goes to the primary database."""
    async with sessions() as plain:
        primary = plain.bind
    replica = primary.execution_options(postgresql_readonly=True)

    class RoutingSession(KwikAsyncSession.sync_session_class):
        def get_bind(self, _mapper: object = None, clause: object = None, **_kwargs: object) -> Engine:
            return (primary if self._flushing or isinstance(clause, written) else replica).sync_engine

    async with KwikAsyncSession(sync_session_class=RoutingSession) as session:
        await CHANGES[name](regular_user, NEW_PASSWORD, Context(session=session, user=None))
        await session.commit()

    assert verify_password(NEW_PASSWORD, (await stored(sessions, regular_user)).hashed_password)


@pytest.mark.parametrize("name", CHANGES)
async def test_a_scoped_session(sessions: Sessions, regular_user: User, name: str) -> None:
    """One that stands for the session of its scope works as that session does."""
    scoped = async_scoped_session(sessions, scopefunc=asyncio.current_task)
    try:
        await CHANGES[name](regular_user, NEW_PASSWORD, Context(session=scoped, user=None))
        await scoped.commit()
    finally:
        await scoped.remove()

    assert verify_password(NEW_PASSWORD, (await stored(sessions, regular_user)).hashed_password)


@pytest.mark.parametrize("name", CHANGES)
async def test_only_the_caller_commits(sessions: Sessions, regular_user: User, name: str) -> None:
    """The handlers of a commit hear of no other, as they would of the end of a savepoint."""
    commits: list[Session] = []

    async with sessions() as session:
        await session.get(User, regular_user.id)
        event.listen(session.sync_session, "after_commit", commits.append)
        await CHANGES[name](regular_user, NEW_PASSWORD, Context(session=session, user=None))
        assert commits == []
        await session.commit()

    assert len(commits) == 1


@pytest.mark.parametrize("name", CHANGES)
async def test_the_password_is_written_once(sessions: Sessions, regular_user: User, name: str) -> None:
    """A trigger of the application sees one update, with another password: here it refuses the one that is there."""
    async with sessions.begin() as session:
        await session.execute(REFUSE_THE_SAME)
        await session.execute(BEFORE_A_PASSWORD)

    async with sessions.begin() as session:
        await CHANGES[name](regular_user, NEW_PASSWORD, Context(session=session, user=None))

    assert verify_password(NEW_PASSWORD, (await stored(sessions, regular_user)).hashed_password)


@pytest.mark.parametrize("begun", [False, True])
@pytest.mark.parametrize(
    ("name", "change"),
    [
        ("change_password", {"hashed_password": "another hash"}),
        ("reset_password", {"is_active": False}),
        ("admin_reset_password", {"is_active": False}),
    ],
)
async def test_a_refusal_leaves_nothing_behind(  # noqa: PLR0913
    sessions: Sessions,
    regular_user: User,
    monkeypatch: pytest.MonkeyPatch,
    name: str,
    change: dict[str, object],
    *,
    begun: bool,
) -> None:
    """The user is as before, and the session writes what comes next, but nothing that a listener has added for it."""
    meanwhile(monkeypatch, lambda: write(sessions, update(User).where(User.id == regular_user.id).values(change)))
    held, kept, noted = marker_name(), marker_name(), marker_name()
    async with sessions.begin() as session:
        role = Role(name=held, is_active=True, creator_user_id=regular_user.id)
        session.add(role)
        await session.flush()
        session.add(UserRole(user_id=regular_user.id, role_id=role.id, creator_user_id=regular_user.id))

    def note(session: Session, _flush_context: object, _instances: object) -> None:
        if user in session.dirty and session.is_modified(user):
            session.add(Role(name=noted, is_active=True, creator_user_id=user.id))

    async with sessions() as session:
        statement = select(User).where(User.id == regular_user.id).options(selectinload(User.roles))
        user = (await session.scalars(statement)).one()
        if begun:
            session.add(Role(name=kept, is_active=True, creator_user_id=user.id))
        else:
            await session.commit()
        event.listen(session.sync_session, "before_flush", note)

        with pytest.raises((AuthenticationFailedError, InactiveUserError)):
            await CHANGES[name](regular_user, NEW_PASSWORD, Context(session=session, user=None))

        assert (user.hashed_password, user.email) == (regular_user.hashed_password, regular_user.email)
        assert [role.name for role in user.roles] == [held]
        assert not session.is_modified(user)
        if not begun:
            session.add(Role(name=kept, is_active=True, creator_user_id=user.id))
        await session.commit()

    async with sessions() as session:
        assert list(await session.scalars(select(Role.name).where(Role.name.in_([kept, noted])))) == [kept]
        written = await session.get(User, regular_user.id)
        assert {key: getattr(written, key) for key in change} == change
