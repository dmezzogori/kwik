"""
`crud_users` holds no database connection while a password is checked or hashed.

It gives back only the connection that it took itself: a transaction that the caller has begun stays as it is.
"""

from __future__ import annotations

import asyncio
from typing import TYPE_CHECKING

import pytest
from sqlalchemy import func, inspect, select
from sqlalchemy.ext.asyncio import AsyncSession, async_scoped_session

import kwik.crud.users as users_module
from kwik.crud import Context, crud_users
from kwik.database import after_commit, create_async_session, create_async_session_factory
from kwik.exceptions import AuthenticationFailedError
from kwik.models import Role
from kwik.schemas import UserPasswordChange, UserRegistration
from kwik.security import generate_password_reset_token, verify_password_reset_token
from tests.shared import marker_name

if TYPE_CHECKING:
    from collections.abc import AsyncGenerator, Awaitable, Callable

    from sqlalchemy.ext.asyncio import AsyncEngine

    from kwik.crud import NoUserCtx
    from kwik.database import KwikAsyncSession
    from kwik.models import User
    from kwik.settings import BaseKwikSettings

    type Write = Callable[[User, NoUserCtx], Awaitable[User]]

UNKNOWN_EMAIL = "nobody@example.com"
# The one that the seed gives to `regular_user`.
REGULAR_USER_PASSWORD = "regularpassword123"
WRONG_PASSWORD = "not-the-password"
NEW_PASSWORD = "the-password-of-later"
NEW_EMAIL = "somebody-new@example.com"
# Holds until the end of the transaction, as `SET LOCAL` does.
SET_TENANT = select(func.set_config("kwik.tenant", "acme", True))  # noqa: FBT003 - an argument of PostgreSQL
TENANT = select(func.current_setting("kwik.tenant", True))  # noqa: FBT003 - an argument of PostgreSQL

# Each writes the hash of `NEW_PASSWORD` for the user that it is given.
CHANGES: dict[str, Write] = {
    "change_password": lambda user, context: crud_users.change_password(
        user_id=user.id,
        obj_in=UserPasswordChange(old_password=REGULAR_USER_PASSWORD, new_password=NEW_PASSWORD),
        context=context,
    ),
    "reset_password": lambda user, context: crud_users.reset_password(
        email=user.email, password=NEW_PASSWORD, context=context
    ),
    "admin_reset_password": lambda user, context: crud_users.admin_reset_password(
        user_id=user.id, password=NEW_PASSWORD, context=context
    ),
}
# And each of these does so for a user that it creates.
CREATIONS: dict[str, Write] = {
    "create": lambda _user, context: crud_users.create(obj_in=somebody_new(), context=context),
    "create_if_not_exist": lambda _user, context: crud_users.create_if_not_exist(
        obj_in=somebody_new(), context=context, filters={"email": NEW_EMAIL}
    ),
}
WRITES = CHANGES | CREATIONS


def somebody_new() -> UserRegistration:
    """Return the data of a user that does not exist."""
    return UserRegistration(name="Somebody", surname="New", email=NEW_EMAIL, password=NEW_PASSWORD)


@pytest.fixture
async def separate_session(engine: AsyncEngine, regular_user: User) -> AsyncGenerator[KwikAsyncSession, None]:  # noqa: ARG001 - commits for real
    """Yield a session with a connection of its own, as a request has one."""
    session = create_async_session(engine)
    try:
        yield session
    finally:
        await session.close()


def watch(monkeypatch: pytest.MonkeyPatch, session: AsyncSession) -> list[bool]:
    """Return a list that gets, for each use of bcrypt, whether `session` is in a transaction meanwhile."""
    in_transaction: list[bool] = []

    def watched[**P, T](check: Callable[P, T]) -> Callable[P, T]:
        def note(*args: P.args, **kwargs: P.kwargs) -> T:
            in_transaction.append(session.in_transaction())
            return check(*args, **kwargs)

        return note

    for name in ("check_password", "burn_password_check_async", "hash_password"):
        monkeypatch.setattr(users_module, name, watched(getattr(users_module, name)))
    return in_transaction


async def test_the_connection_is_back_during_the_check(
    separate_session: KwikAsyncSession, regular_user: User, monkeypatch: pytest.MonkeyPatch
) -> None:
    """For the right password, a wrong one and an address that nobody has; the user keeps its values."""
    in_transaction = watch(monkeypatch, separate_session)
    context = Context(session=separate_session, user=None)

    user = await crud_users.authenticate(email=regular_user.email, password=REGULAR_USER_PASSWORD, context=context)
    for email in (regular_user.email, UNKNOWN_EMAIL):
        with pytest.raises(AuthenticationFailedError):
            await crud_users.authenticate(email=email, password=WRONG_PASSWORD, context=context)

    assert in_transaction == [False, False, False]
    assert (user.id, user.email) == (regular_user.id, regular_user.email)
    assert user in separate_session


@pytest.mark.parametrize("flushed", [True, False])
async def test_the_work_of_the_caller_stays_open(
    separate_session: KwikAsyncSession, regular_user: User, *, flushed: bool
) -> None:
    """What the session has written or only holds is neither committed nor rolled back, whatever the answer is."""
    context = Context(session=separate_session, user=None)
    name = marker_name()
    separate_session.add(Role(name=name, is_active=True, creator_user_id=regular_user.id))
    if flushed:
        await separate_session.flush()
    transaction = separate_session.sync_session.get_transaction()

    await crud_users.authenticate(email=regular_user.email, password=REGULAR_USER_PASSWORD, context=context)
    with pytest.raises(AuthenticationFailedError):
        await crud_users.authenticate(email=UNKNOWN_EMAIL, password=WRONG_PASSWORD, context=context)

    assert separate_session.sync_session.get_transaction() is transaction
    written = select(Role.id).where(Role.name == name)
    assert await separate_session.scalar(written) is not None
    await separate_session.rollback()
    assert await separate_session.scalar(written) is None


async def test_a_waiting_callback_waits_for_the_commit_of_the_caller(
    separate_session: KwikAsyncSession, regular_user: User
) -> None:
    """The end of the reading is no commit that `after_commit` speaks of."""
    calls: list[str] = []
    after_commit(separate_session, calls.append, "committed")

    await crud_users.authenticate(
        email=regular_user.email, password=REGULAR_USER_PASSWORD, context=Context(session=separate_session, user=None)
    )
    assert calls == []

    await separate_session.commit()
    assert calls == ["committed"]


async def test_a_session_that_expires_its_objects(
    engine: AsyncEngine, regular_user: User, monkeypatch: pytest.MonkeyPatch
) -> None:
    """The user keeps its values there too, until the caller commits."""
    async with AsyncSession(engine) as session:
        in_transaction = watch(monkeypatch, session)
        user = await crud_users.authenticate(
            email=regular_user.email, password=REGULAR_USER_PASSWORD, context=Context(session=session, user=None)
        )

        assert in_transaction == [False]
        assert user.email == regular_user.email
        await session.commit()
        assert "email" in inspect(user).expired_attributes


async def test_a_scoped_session(engine: AsyncEngine, regular_user: User, monkeypatch: pytest.MonkeyPatch) -> None:
    """One that stands for the session of its scope works as that session does."""
    scoped = async_scoped_session(create_async_session_factory(engine), scopefunc=asyncio.current_task)
    in_transaction = watch(monkeypatch, scoped())
    try:
        user = await crud_users.authenticate(
            email=regular_user.email, password=REGULAR_USER_PASSWORD, context=Context(session=scoped, user=None)
        )
    finally:
        await scoped.remove()

    assert in_transaction == [False]
    assert user.email == regular_user.email


@pytest.mark.parametrize("name", WRITES)
async def test_the_connection_is_back_during_the_hashing(
    separate_session: KwikAsyncSession, regular_user: User, monkeypatch: pytest.MonkeyPatch, name: str
) -> None:
    """Whatever the method has read before; what it writes then waits for the commit of the caller."""
    in_transaction = watch(monkeypatch, separate_session)
    context = Context(session=separate_session, user=None)

    user = await WRITES[name](regular_user, context)

    assert in_transaction
    assert not any(in_transaction)
    email = user.email
    assert await crud_users.authenticate(email=email, password=NEW_PASSWORD, context=context) is user
    await separate_session.rollback()
    with pytest.raises(AuthenticationFailedError):
        await crud_users.authenticate(email=email, password=NEW_PASSWORD, context=context)


@pytest.mark.parametrize("name", WRITES)
@pytest.mark.parametrize("begun_with", ["a row", "a new object", "a setting"])
async def test_a_hashing_leaves_the_transaction_of_the_caller_open(
    separate_session: KwikAsyncSession,
    regular_user: User,
    monkeypatch: pytest.MonkeyPatch,
    name: str,
    begun_with: str,
) -> None:
    """What is not committed can still be rolled back, and a setting of the transaction holds until its end."""
    in_transaction = watch(monkeypatch, separate_session)
    role = marker_name()
    await separate_session.execute(SET_TENANT)
    if begun_with != "a setting":
        separate_session.add(Role(name=role, is_active=True, creator_user_id=regular_user.id))
    if begun_with == "a row":
        await separate_session.flush()
    transaction = separate_session.sync_session.get_transaction()

    await WRITES[name](regular_user, Context(session=separate_session, user=None))

    assert all(in_transaction)
    assert separate_session.sync_session.get_transaction() is transaction
    assert await separate_session.scalar(TENANT) == "acme"
    await separate_session.rollback()
    assert await separate_session.scalar(select(Role.id).where(Role.name == role)) is None


async def test_the_check_of_a_reset_token_gives_the_connection_back(
    separate_session: KwikAsyncSession, regular_user: User, settings: BaseKwikSettings
) -> None:
    """So the reset that follows holds none; a transaction of the caller stays open."""
    context = Context(session=separate_session, user=None)
    token = generate_password_reset_token(
        email=regular_user.email, settings=settings, password_hash=regular_user.hashed_password
    )

    assert await verify_password_reset_token(token, settings=settings, context=context) == regular_user.email
    assert not separate_session.in_transaction()

    await separate_session.execute(SET_TENANT)
    assert await verify_password_reset_token(token, settings=settings, context=context) == regular_user.email
    assert await separate_session.scalar(TENANT) == "acme"
