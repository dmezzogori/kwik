"""
What happens to an account while its new password is hashed, on connections of their own and with real commits.

Hashing takes long. The row is written only if it is still there and as the method has found it: nobody gets an account
back that was deleted or deactivated meanwhile, and a password that was right before is no reason to replace a new one.
"""

from __future__ import annotations

import asyncio
from http import HTTPStatus
from typing import TYPE_CHECKING

import pytest
from sqlalchemy import Update, delete, select, update
from sqlalchemy.ext.asyncio import AsyncSession

import kwik.api.endpoints.users as users_endpoints
import kwik.crud.users as users_module
from kwik.crud import Context, crud_users
from kwik.database import KwikAsyncSession
from kwik.exceptions import AuthenticationFailedError, InactiveUserError, UserNotFoundError
from kwik.exceptions.base import TokenValidationError
from kwik.models import User
from kwik.schemas import UserPasswordChange
from kwik.security import generate_password_reset_token, hash_password, verify_password, verify_password_reset_token
from kwik.testing import IdentityAwareTestClient

if TYPE_CHECKING:
    from collections.abc import Awaitable, Callable
    from types import ModuleType

    from sqlalchemy import Engine
    from sqlalchemy.ext.asyncio import async_sessionmaker
    from sqlalchemy.sql.dml import UpdateBase

    from kwik.crud import NoUserCtx
    from kwik.settings import BaseKwikSettings
    from kwik.testing.client import KwikClient

    type Sessions = async_sessionmaker[KwikAsyncSession]
    type Change = Callable[[User, str, NoUserCtx], Awaitable[User]]

API = "/api/v1"
RESET_PATH = f"{API}/login/reset-password"
# The one that the seed gives to `regular_user`.
OLD_PASSWORD = "regularpassword123"
NEW_PASSWORD = "the-password-of-later"
OTHER_PASSWORD = "the-password-of-meanwhile"
NEW_EMAIL = "moved@example.com"
NEW_SURNAME = "Renamed"
TWO_REQUESTS = 2
# Only ends a test whose requests wait for each other.
MEETING_TIMEOUT = 30.0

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


@pytest.mark.parametrize("name", RESETS)
async def test_a_reset_token_is_for_the_password_that_it_was_made_for(
    sessions: Sessions, regular_user: User, settings: BaseKwikSettings, name: str
) -> None:
    """A change after the check of the token ends it as one before the check does; the next reset needs no token."""
    token = generate_password_reset_token(
        email=regular_user.email, settings=settings, password_hash=regular_user.hashed_password
    )

    async with sessions() as session:
        context = Context(session=session, user=None)
        assert await verify_password_reset_token(token, settings=settings, context=context) == regular_user.email
        await set_password(sessions, regular_user, OTHER_PASSWORD)
        with pytest.raises(TokenValidationError):
            await CHANGES[name](regular_user, NEW_PASSWORD, context)
        await session.rollback()
        assert verify_password(OTHER_PASSWORD, (await stored(sessions, regular_user)).hashed_password)

        await CHANGES[name](regular_user, NEW_PASSWORD, context)
        await session.commit()

    assert verify_password(NEW_PASSWORD, (await stored(sessions, regular_user)).hashed_password)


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
    monkeypatch.setattr(type(crud_users), "is_active", staticmethod(lambda user: user))
    await write(sessions, update(User).where(User.id == regular_user.id).values(is_active=False))

    async with sessions.begin() as session:
        await CHANGES[name](regular_user, NEW_PASSWORD, Context(session=session, user=None))

    after = await stored(sessions, regular_user)
    assert not after.is_active
    assert verify_password(NEW_PASSWORD, after.hashed_password)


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
async def test_a_session_that_reads_from_a_replica(sessions: Sessions, regular_user: User, name: str) -> None:
    """The row is held with an update, which such a session sends to the primary database, as it does each flush."""
    async with sessions() as plain:
        primary = plain.bind
    replica = primary.execution_options(postgresql_readonly=True)

    class RoutingSession(KwikAsyncSession.sync_session_class):
        def get_bind(self, _mapper: object = None, clause: object = None, **_kwargs: object) -> Engine:
            return (primary if self._flushing or isinstance(clause, Update) else replica).sync_engine

    async with KwikAsyncSession(sync_session_class=RoutingSession) as session:
        await CHANGES[name](regular_user, NEW_PASSWORD, Context(session=session, user=None))
        await session.commit()

    async with sessions() as session:
        written = await session.scalar(select(User.hashed_password).where(User.id == regular_user.id))
    assert verify_password(NEW_PASSWORD, written)
