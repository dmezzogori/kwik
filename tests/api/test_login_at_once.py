"""
A login while the password, or the account, changes: requests that overlap, with real transactions.

Checking a password takes long. No session is left that was opened with one that is no longer the password of the
account, wherever the store of the application saves its sessions, and whichever of the two requests is first.
"""

from __future__ import annotations

import asyncio
import json
from dataclasses import asdict, fields
from datetime import UTC, datetime, timedelta
from functools import partial
from http import HTTPStatus
from typing import TYPE_CHECKING, Annotated
from uuid import uuid4

import bcrypt
import pytest
from fastapi import APIRouter, Depends, Request
from fastapi.security import OAuth2PasswordRequestForm  # noqa: TC002 - FastAPI resolves annotations at runtime
from sqlalchemy import DateTime, ForeignKey, String, delete, event, func, select, text, update
from sqlalchemy.ext.asyncio import async_sessionmaker
from sqlalchemy.orm import DeclarativeBase, Mapped, Session, mapped_column

import kwik.api.endpoints.login as login_endpoints
import kwik.api.endpoints.users as users_endpoints
import kwik.auth.checked as checked_module
import kwik.crud.users as users_module
from kwik.api.api import build_api_router
from kwik.applications import Kwik
from kwik.auth import (
    AuthSession,
    CheckedAccount,
    InMemoryAuthSessionStore,
    issue_session,
    open_checked_session,
    store_for,
)
from kwik.crud import Context, crud_users
from kwik.database import KwikAsyncSession
from kwik.dependencies import AuthSessions, NoUserContext, Settings  # noqa: TC001 - as above
from kwik.exceptions import AuthenticationFailedError
from kwik.models import Role, User, UserRole
from kwik.schemas import Token
from kwik.security import hash_password, verify_password
from kwik.testing import IdentityAwareTestClient
from kwik.testing.query_counting import captured_statements
from tests.shared import marker_name
from tests.support import WAIT_LIMIT, until_one_waits

if TYPE_CHECKING:
    from collections.abc import AsyncGenerator, Awaitable, Callable
    from types import ModuleType

    import httpx2
    from sqlalchemy import Connection, Engine
    from sqlalchemy.ext.asyncio import AsyncSession

    from kwik.auth import AuthSessionStore
    from kwik.crud import MaybeUserCtx
    from kwik.settings import BaseKwikSettings
    from kwik.testing.client import KwikClient

    type Act = Callable[[], Awaitable[object]]
    type LogIn = Callable[[], Awaitable[httpx2.Response]]
    type ChangeBy = Callable[[User, KwikClient, User], LogIn]

API = "/api/v1"
LOGIN_URL = f"{API}/login/access-token"
OWN_LOGIN_URL = f"{API}/own-login"
CHECKED_LOGIN_URL = f"{API}/checked-login"
IMPERSONATE_URL = f"{API}/login/impersonate"
STOP_URL = f"{API}/login/stop_impersonating"
ME_URL = f"{API}/users/me"
# The one that the seed gives to `regular_user`.
OLD_PASSWORD = "regularpassword123"
NEW_PASSWORD = "the-password-of-later"
NEW_EMAIL = "moved@example.com"
INVALID_TOKEN = 'Bearer error="invalid_token"'
# What a hash begins with that kwik makes, and the cost of an older one.
PRESENT_COST = "$2b$12$"
LOW_COST = 4
STAMP = "seen by a listener"
ID_LENGTH = 64
TWO_LOGINS = 2


class SessionBase(DeclarativeBase):
    """The base of the table of the sessions, which only the databases of these tests have."""


class SessionRow(SessionBase):
    """An auth session, as an application saves it."""

    __tablename__ = "kwik_test_login_session"

    id: Mapped[str] = mapped_column(String(ID_LENGTH), primary_key=True)
    user_id: Mapped[int] = mapped_column(ForeignKey(User.__table__.c.id))
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True))
    expires_at: Mapped[datetime] = mapped_column(DateTime(timezone=True))
    refresh_token_id: Mapped[str] = mapped_column(String(ID_LENGTH))
    impersonator_user_id: Mapped[int | None]
    parent_session_id: Mapped[str | None] = mapped_column(String(ID_LENGTH))
    previous_refresh_token_id: Mapped[str | None] = mapped_column(String(ID_LENGTH))
    rotated_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))
    revoked_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))

    def as_auth_session(self) -> AuthSession:
        """Return the record that kwik knows."""
        return AuthSession(**{field.name: getattr(self, field.name) for field in fields(AuthSession)})


class RequestStore:
    """A store on the database session that it is given, as that of the request."""

    def __init__(self, db: AsyncSession) -> None:
        """Keep the session."""
        self.db = db

    async def create(self, session: AuthSession) -> None:
        """Add a row, which others see after the commit of the request."""
        self.db.add(SessionRow(**vars(session)))
        await self.db.flush()

    async def get(self, session_id: str) -> AuthSession | None:
        """Return the record."""
        row = await self.db.get(SessionRow, session_id, populate_existing=True)
        return None if row is None else row.as_auth_session()

    async def update(self, session: AuthSession) -> None:
        """Replace the row."""
        await self.db.merge(SessionRow(**vars(session)))

    async def rotate(self, session_id: str, **_: object) -> AuthSession | None:
        """Do nothing: no test here refreshes a session."""
        return await self.get(session_id)

    async def revoke(self, session_id: str, *, at: datetime) -> None:
        """Revoke the session and its children."""
        await self._revoke((SessionRow.id == session_id) | (SessionRow.parent_session_id == session_id), at)

    async def revoke_user(self, user_id: int, *, at: datetime, except_session_id: str | None = None) -> None:
        """Revoke what the user has signed in to, and the children."""
        own = select(SessionRow.id).where(
            SessionRow.user_id == user_id,
            SessionRow.impersonator_user_id.is_(None),
            SessionRow.id != (except_session_id or ""),
        )
        await self._revoke(SessionRow.id.in_(own) | SessionRow.parent_session_id.in_(own), at)

    async def _revoke(self, which: object, at: datetime) -> None:
        await self.db.execute(
            update(SessionRow)
            .where(which, SessionRow.revoked_at.is_(None))
            .values(revoked_at=at)
            .execution_options(synchronize_session=False)
        )

    async def everything(self) -> list[AuthSession]:
        """Return all records."""
        return [row.as_auth_session() for row in await self.db.scalars(select(SessionRow))]


class OwnConnectionStore:
    """
    A store that saves each session in a transaction of its own, which others see at once.

    `create` locks the row of the user first, as one does that writes there when the last login was.
    """

    def __init__(self, sessions: async_sessionmaker[KwikAsyncSession]) -> None:
        """Keep the factory of the database sessions."""
        self.sessions = sessions

    async def create(self, session: AuthSession) -> None:
        """Lock the user, add the row and commit."""
        async with self.sessions.begin() as db:
            await db.execute(select(User.id).where(User.id == session.user_id).with_for_update())
            await RequestStore(db).create(session)

    async def get(self, session_id: str) -> AuthSession | None:
        """Return the record."""
        async with self.sessions.begin() as db:
            return await RequestStore(db).get(session_id)

    async def update(self, session: AuthSession) -> None:
        """Replace the row."""
        async with self.sessions.begin() as db:
            await RequestStore(db).update(session)

    async def rotate(self, session_id: str, **_: object) -> AuthSession | None:
        """Do nothing, as `RequestStore`."""
        return await self.get(session_id)

    async def revoke(self, session_id: str, *, at: datetime) -> None:
        """Revoke the session and its children, and commit."""
        async with self.sessions.begin() as db:
            await RequestStore(db).revoke(session_id, at=at)

    async def revoke_user(self, user_id: int, *, at: datetime, except_session_id: str | None = None) -> None:
        """Revoke what the user has signed in to, and commit."""
        async with self.sessions.begin() as db:
            await RequestStore(db).revoke_user(user_id, at=at, except_session_id=except_session_id)

    async def everything(self) -> list[AuthSession]:
        """Return all records."""
        async with self.sessions.begin() as db:
            return await RequestStore(db).everything()


class MemoryStore(InMemoryAuthSessionStore):
    """A store without a database."""

    async def everything(self) -> list[AuthSession]:
        """Return all records."""
        return list(self._sessions.values())


ON_REQUEST = "on the session of the request"
ON_ITS_OWN = "on a connection of its own"
IN_MEMORY = "in memory"
CLASSES = {ON_REQUEST: RequestStore, ON_ITS_OWN: OwnConnectionStore, IN_MEMORY: MemoryStore}

router = APIRouter()
router.include_router(build_api_router())


@router.post("/own-login", response_model=Token)
async def own_login(
    request: Request,
    form_data: Annotated[OAuth2PasswordRequestForm, Depends()],
    settings: Settings,
    context: NoUserContext,
    store: AuthSessions,
) -> Token:
    """Leave the login to kwik's function, and do what the test asks for before the commit."""
    token = await login_endpoints.login_access_token(form_data, settings, context, store)
    await request.app.state.before_commit()
    return token


@router.post("/checked-login", response_model=Token)
async def checked_login(
    form_data: Annotated[OAuth2PasswordRequestForm, Depends()],
    settings: Settings,
    context: NoUserContext,
    store: AuthSessions,
) -> Token:
    """Check the password and open the session in two steps, as the handbook says."""
    user = await crud_users.authenticate(email=form_data.username, password=form_data.password, context=context)
    account = await CheckedAccount.of(user, context.session)
    return (await open_checked_session(account, session=context.session, settings=settings, store=store)).token


@pytest.fixture(scope="session")
def kwik_app(settings: BaseKwikSettings) -> Kwik:
    """Return an application with the two login routes above; each test gives it a store."""
    return Kwik(settings=settings, api_router=router)


@pytest.fixture
def sessions(concurrent_client: KwikClient) -> async_sessionmaker[KwikAsyncSession]:
    """Return the factory of sessions on the database of the test."""
    return concurrent_client.app.state.SessionLocal


async def use_store(client: KwikClient, sessions: async_sessionmaker[KwikAsyncSession], kind: str) -> None:
    """Give the application an empty store of the kind."""
    async with sessions.begin() as session:
        await (await session.connection()).run_sync(SessionBase.metadata.create_all)
    lasting = OwnConnectionStore(sessions) if kind == ON_ITS_OWN else MemoryStore()

    def make(_request: object, session: AsyncSession, _settings: object) -> AuthSessionStore:
        return RequestStore(session) if kind == ON_REQUEST else lasting

    client.app.state.auth_session_store_factory = make


@pytest.fixture(params=[ON_REQUEST, ON_ITS_OWN, IN_MEMORY])
async def kind_of_store(
    request: pytest.FixtureRequest, concurrent_client: KwikClient, sessions: async_sessionmaker[KwikAsyncSession]
) -> str:
    """Give the application each kind of store in turn, and return its name."""
    await use_store(concurrent_client, sessions, request.param)
    return request.param


@pytest.fixture
def log_in(concurrent_client: KwikClient, regular_user: User) -> LogIn:
    """Return a function that logs the user in with the password that the seed has given them."""
    email = regular_user.email
    return lambda: concurrent_client.post(LOGIN_URL, data={"username": email, "password": OLD_PASSWORD})


async def saved(client: KwikClient, user: User) -> list[AuthSession]:
    """Return the sessions of the user that the store has."""
    async with client.app.state.SessionLocal() as session:
        everything = await store_for(client.app, session).everything()
    return [record for record in everything if record.user_id == user.id]


async def usable(client: KwikClient, user: User) -> list[AuthSession]:
    """Return the sessions of the user that nobody has revoked."""
    return [record for record in await saved(client, user) if record.revoked_at is None]


def then(monkeypatch: pytest.MonkeyPatch, owner: ModuleType | type, name: str, act: Act) -> None:
    """Run `act` once, when the function `name` of `owner` has done its work and before its caller goes on."""
    real = getattr(owner, name)

    async def and_act(*args: object, **kwargs: object) -> object:
        result = await real(*args, **kwargs)
        monkeypatch.setattr(owner, name, real)
        await act()
        return result

    monkeypatch.setattr(owner, name, and_act)


class Meanwhile:
    """A request that begins while another one runs, and goes on until it ends or waits for the lock of that one."""

    def __init__(self, sessions: async_sessionmaker[KwikAsyncSession], send: LogIn) -> None:
        """Keep what to send."""
        self.sessions = sessions
        self.send = send
        self.request: asyncio.Future[httpx2.Response] | None = None

    async def __call__(self) -> None:
        """Send the request, and return when it has ended or waits."""
        self.request = asyncio.ensure_future(self.send())
        waits = asyncio.ensure_future(until_one_waits(self.sessions))
        done, _ = await asyncio.wait({self.request, waits}, return_when=asyncio.FIRST_COMPLETED)
        if waits in done:
            waits.result()
        waits.cancel()
        await asyncio.wait({waits})

    async def response(self) -> httpx2.Response:
        """Return the answer, after the other request has ended."""
        async with asyncio.timeout(WAIT_LIMIT):
            return await self.request


def reset_by(admin: User, client: KwikClient, user: User) -> LogIn:
    """Return a function that gives the user another password through the route for administrators."""
    path = f"{API}/users/{user.id}/reset-password"
    return lambda: IdentityAwareTestClient(client).put_as(admin, path, json={"new_password": NEW_PASSWORD})


def deactivate_by(admin: User, client: KwikClient, user: User) -> LogIn:
    """Return a function that deactivates the user through the route for administrators."""
    path = f"{API}/users/{user.id}"
    return lambda: IdentityAwareTestClient(client).put_as(admin, path, json={"is_active": False})


# The changes that end the sessions of a user.
ENDS = pytest.mark.parametrize("change_by", [reset_by, deactivate_by])


async def write(sessions: async_sessionmaker[KwikAsyncSession], statement: object) -> None:
    """Commit a statement in a session of its own."""
    async with sessions.begin() as session:
        await session.execute(statement)


@pytest.mark.usefixtures("kind_of_store")
@pytest.mark.parametrize("change", ["another password", "deactivated", "deleted"])
@pytest.mark.parametrize("path", [LOGIN_URL, CHECKED_LOGIN_URL])
async def test_a_login_needs_the_account_of_now(  # noqa: PLR0913, PLR0917
    concurrent_client: KwikClient,
    sessions: async_sessionmaker[KwikAsyncSession],
    admin_user: User,
    regular_user: User,
    monkeypatch: pytest.MonkeyPatch,
    path: str,
    change: str,
) -> None:
    """What changes while the password is checked counts: the answer is that to a wrong password, and nothing opens."""
    this_user = User.id == regular_user.id
    acts: dict[str, Act] = {
        "another password": reset_by(admin_user, concurrent_client, regular_user),
        "deactivated": lambda: write(sessions, update(User).where(this_user).values(is_active=False)),
        "deleted": lambda: write(sessions, delete(User).where(this_user)),
    }
    form = {"username": regular_user.email, "password": OLD_PASSWORD}
    wrong = await concurrent_client.post(path, data=form | {"password": NEW_PASSWORD})
    then(monkeypatch, users_module, "check_password", acts[change])

    response = await concurrent_client.post(path, data=form)

    assert response.status_code == wrong.status_code == HTTPStatus.UNAUTHORIZED
    assert response.json() == wrong.json()
    assert await saved(concurrent_client, regular_user) == []


@ENDS
async def test_a_change_that_comes_when_the_session_is_opened(  # noqa: PLR0913, PLR0917
    concurrent_client: KwikClient,
    sessions: async_sessionmaker[KwikAsyncSession],
    kind_of_store: str,
    admin_user: User,
    regular_user: User,
    monkeypatch: pytest.MonkeyPatch,
    log_in: LogIn,
    change_by: ChangeBy,
) -> None:
    """The change is done, or waits, before the login goes on. Whichever it is, the session ends."""
    change = Meanwhile(sessions, change_by(admin_user, concurrent_client, regular_user))
    then(monkeypatch, CLASSES[kind_of_store], "create", change)

    response = await log_in()

    assert (await change.response()).status_code == HTTPStatus.OK
    assert response.status_code == HTTPStatus.UNAUTHORIZED
    assert await usable(concurrent_client, regular_user) == []


@ENDS
@pytest.mark.usefixtures("kind_of_store")
async def test_a_change_waits_for_a_login_that_is_done_but_not_committed(
    concurrent_client: KwikClient,
    sessions: async_sessionmaker[KwikAsyncSession],
    admin_user: User,
    regular_user: User,
    change_by: ChangeBy,
) -> None:
    """The login was right when it ended; the change then finds its session and revokes it."""
    change = Meanwhile(sessions, change_by(admin_user, concurrent_client, regular_user))
    concurrent_client.app.state.before_commit = change

    response = await concurrent_client.post(
        OWN_LOGIN_URL, data={"username": regular_user.email, "password": OLD_PASSWORD}
    )

    assert response.status_code == HTTPStatus.OK
    assert (await change.response()).status_code == HTTPStatus.OK
    assert await usable(concurrent_client, regular_user) == []
    headers = {"Authorization": f"Bearer {response.json()['access_token']}"}
    assert (await concurrent_client.get(ME_URL, headers=headers)).status_code == HTTPStatus.UNAUTHORIZED


@ENDS
@pytest.mark.usefixtures("kind_of_store")
@pytest.mark.parametrize("path", [LOGIN_URL, CHECKED_LOGIN_URL])
async def test_a_login_waits_for_a_change_that_is_done_but_not_committed(  # noqa: PLR0913, PLR0917
    concurrent_client: KwikClient,
    sessions: async_sessionmaker[KwikAsyncSession],
    admin_user: User,
    regular_user: User,
    monkeypatch: pytest.MonkeyPatch,
    path: str,
    change_by: ChangeBy,
) -> None:
    """The change has revoked what there was, and the login sees the account of now only after the commit."""
    form = {"username": regular_user.email, "password": OLD_PASSWORD}
    login = Meanwhile(sessions, lambda: concurrent_client.post(path, data=form))
    then(monkeypatch, users_endpoints, "_revoke_user_sessions", login)

    response = await change_by(admin_user, concurrent_client, regular_user)()

    assert response.status_code == HTTPStatus.OK
    assert (await login.response()).status_code == HTTPStatus.UNAUTHORIZED
    assert await usable(concurrent_client, regular_user) == []


@pytest.mark.usefixtures("kind_of_store")
async def test_two_logins_at_once_both_succeed(
    concurrent_client: KwikClient, sessions: async_sessionmaker[KwikAsyncSession], regular_user: User, log_in: LogIn
) -> None:
    """The second waits until the first is committed, and is no change."""
    second = Meanwhile(sessions, log_in)
    concurrent_client.app.state.before_commit = second

    first = await concurrent_client.post(OWN_LOGIN_URL, data={"username": regular_user.email, "password": OLD_PASSWORD})

    assert first.status_code == (await second.response()).status_code == HTTPStatus.OK
    assert len(await usable(concurrent_client, regular_user)) == TWO_LOGINS


async def test_a_login_and_a_change_of_the_email_both_succeed(  # noqa: PLR0913, PLR0917
    concurrent_client: KwikClient,
    sessions: async_sessionmaker[KwikAsyncSession],
    kind_of_store: str,
    regular_user: User,
    monkeypatch: pytest.MonkeyPatch,
    log_in: LogIn,
) -> None:
    """The row of a session refers to the user, which a new email waits for; it holds nothing that the login needs."""
    change = Meanwhile(
        sessions,
        lambda: IdentityAwareTestClient(concurrent_client).put_as(
            regular_user, ME_URL, json={"email": NEW_EMAIL, "current_password": OLD_PASSWORD}
        ),
    )
    then(monkeypatch, CLASSES[kind_of_store], "create", change)

    response = await log_in()

    assert response.status_code == (await change.response()).status_code == HTTPStatus.OK


@pytest.mark.usefixtures("kind_of_store")
async def test_a_user_who_is_deleted_just_before_the_session_is_saved(
    concurrent_client: KwikClient,
    sessions: async_sessionmaker[KwikAsyncSession],
    regular_user: User,
    monkeypatch: pytest.MonkeyPatch,
    log_in: LogIn,
) -> None:
    """The store may refuse the session, whose row refers to the user. The answer is that to a wrong password."""
    this_user = delete(User).where(User.id == regular_user.id)
    then(monkeypatch, checked_module, "_commit_own_transaction", lambda: write(sessions, this_user))

    assert (await log_in()).status_code == HTTPStatus.UNAUTHORIZED
    assert await usable(concurrent_client, regular_user) == []


async def test_a_login_that_waits_longer_than_its_token_lives(  # noqa: PLR0913, PLR0917
    concurrent_client: KwikClient,
    kind_of_store: str,
    settings: BaseKwikSettings,
    admin_user: User,
    regular_user: User,
    monkeypatch: pytest.MonkeyPatch,
    log_in: LogIn,
) -> None:
    """The session is revoked all the same."""
    reset = reset_by(admin_user, concurrent_client, regular_user)

    async def change() -> None:
        await reset()
        monkeypatch.setattr(settings, "SESSION_ACCESS_TOKEN_EXPIRE_MINUTES", 0)

    then(monkeypatch, CLASSES[kind_of_store], "create", change)

    assert (await log_in()).status_code == HTTPStatus.UNAUTHORIZED
    assert await usable(concurrent_client, regular_user) == []


@pytest.mark.parametrize("method", ["get", "revoke"])
async def test_a_store_that_fails_when_a_login_is_refused(  # noqa: PLR0913, PLR0917
    concurrent_client: KwikClient,
    sessions: async_sessionmaker[KwikAsyncSession],
    regular_user: User,
    monkeypatch: pytest.MonkeyPatch,
    loguru_messages: list[str],
    log_in: LogIn,
    method: str,
) -> None:
    """The answer is the refusal, and the log names the session that is left."""
    await use_store(concurrent_client, sessions, ON_ITS_OWN)

    async def fail(*_: object, **__: object) -> None:
        raise ConnectionError(STAMP)

    async def change() -> None:
        await write(sessions, update(User).where(User.id == regular_user.id).values(is_active=False))
        monkeypatch.setattr(OwnConnectionStore, method, fail)

    then(monkeypatch, OwnConnectionStore, "create", change)

    assert (await log_in()).status_code == HTTPStatus.UNAUTHORIZED
    (left,) = await usable(concurrent_client, regular_user)
    (line,) = [message for message in loguru_messages if "could not be revoked" in message]
    assert left.id in line
    assert "ConnectionError" in line


@pytest.mark.parametrize("changed", [False, True])
async def test_what_a_request_has_written_before_its_session_opens(  # noqa: PLR0913, PLR0917
    concurrent_client: KwikClient,
    sessions: async_sessionmaker[KwikAsyncSession],
    kind_of_store: str,
    settings: BaseKwikSettings,
    admin_user: User,
    regular_user: User,
    *,
    changed: bool,
) -> None:
    """It is in one transaction with the session, unless the store has its own: the two last together, or neither."""
    name = marker_name()
    async with sessions() as db:
        user = await crud_users.authenticate(
            email=regular_user.email, password=OLD_PASSWORD, context=Context(session=db, user=None)
        )
        # As it is after an application has kept it somewhere for its second factor.
        account = CheckedAccount(**json.loads(json.dumps(asdict(await CheckedAccount.of(user, db)))))
        db.add(Role(name=name, is_active=True, creator_user_id=admin_user.id))
        await db.flush()
        if changed:
            await write(sessions, update(User).where(User.id == regular_user.id).values(hashed_password="another"))

        opening = open_checked_session(
            account, session=db, settings=settings, store=store_for(concurrent_client.app, db)
        )
        if changed:
            with pytest.raises(AuthenticationFailedError) as refused:
                await opening
            assert (refused.value.reason, refused.value.user_id) == ("changed", regular_user.id)
        else:
            issued = await opening
            seen = await usable(concurrent_client, regular_user)
            assert seen == ([] if kind_of_store == ON_REQUEST else [issued.record])
        await db.commit()

    async with sessions() as db:
        assert await db.scalar(select(func.count()).where(Role.name == name)) == (0 if changed else 1)
    assert len(await usable(concurrent_client, regular_user)) == (0 if changed else 1)


@pytest.mark.usefixtures("kind_of_store")
async def test_a_checked_session_that_continues_another_keeps_its_age(
    concurrent_client: KwikClient,
    sessions: async_sessionmaker[KwikAsyncSession],
    settings: BaseKwikSettings,
    regular_user: User,
) -> None:
    """`continues` and `now` mean what they mean for `open_session`."""
    before = datetime.now(UTC).replace(microsecond=0) - timedelta(days=1)
    async with sessions.begin() as db:
        store = store_for(concurrent_client.app, db)
        earlier = await issue_session(user_id=regular_user.id, settings=settings, store=store, now=before)
        account = await CheckedAccount.of(regular_user, db)

        issued = await open_checked_session(
            account, session=db, settings=settings, store=store, continues=earlier.record
        )

    assert issued.record.created_at == before
    assert issued.record.expires_at == earlier.record.expires_at


@pytest.mark.usefixtures("kind_of_store")
async def test_no_checked_session_opens_for_an_inactive_account(
    concurrent_client: KwikClient,
    sessions: async_sessionmaker[KwikAsyncSession],
    settings: BaseKwikSettings,
    regular_user: User,
) -> None:
    """Whoever took the account may not have looked, and the session would work once somebody activates the user."""
    this_user = update(User).where(User.id == regular_user.id)
    await write(sessions, this_user.values(is_active=False))
    async with sessions() as db:
        account = await CheckedAccount.of(await db.get(User, regular_user.id), db)
        await db.rollback()

        for active in (False, True):
            await write(sessions, this_user.values(is_active=active))
            with pytest.raises(AuthenticationFailedError) as refused:
                await open_checked_session(
                    account, session=db, settings=settings, store=store_for(concurrent_client.app, db)
                )
            assert (refused.value.reason, refused.value.user_id) == ("inactive", regular_user.id)

    assert await saved(concurrent_client, regular_user) == []


async def test_a_checked_session_leaves_no_transaction_open_while_the_store_saves_it(
    concurrent_client: KwikClient,
    sessions: async_sessionmaker[KwikAsyncSession],
    settings: BaseKwikSettings,
    regular_user: User,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """The store may need a connection of its own, and one that the request holds meanwhile could be the last."""
    await use_store(concurrent_client, sessions, ON_ITS_OWN)
    open_meanwhile: list[bool] = []

    async with sessions() as db:
        account = await CheckedAccount.of(regular_user, db)

        async def look() -> None:
            open_meanwhile.append(db.in_transaction())

        then(monkeypatch, OwnConnectionStore, "create", look)
        await open_checked_session(account, session=db, settings=settings, store=store_for(concurrent_client.app, db))
        await db.commit()

    assert open_meanwhile == [False]


async def test_the_login_of_the_handbook_opens_a_session(
    concurrent_client: KwikClient, sessions: async_sessionmaker[KwikAsyncSession], regular_user: User
) -> None:
    """The route that does all by itself gives a token that works."""
    await use_store(concurrent_client, sessions, ON_REQUEST)

    response = await concurrent_client.post(
        CHECKED_LOGIN_URL, data={"username": regular_user.email, "password": OLD_PASSWORD}
    )

    headers = {"Authorization": f"Bearer {response.json()['access_token']}"}
    assert (await concurrent_client.get(ME_URL, headers=headers)).status_code == HTTPStatus.OK


@pytest.mark.usefixtures("kind_of_store")
async def test_no_listener_hears_of_the_user_at_a_login(log_in: LogIn) -> None:
    """Those that take whatever a flush has, or each update of a user, would else write at every login."""
    heard: list[object] = []

    def stamp(session: Session, *_: object) -> None:
        for one in (*session.dirty, *session.new):
            if isinstance(one, User):
                heard.append(one)
                one.surname = STAMP

    def hear(_mapper: object, _connection: object, user: User) -> None:
        heard.append(user)

    listeners = [
        *((Session, name, stamp) for name in ("before_flush", "after_flush", "after_flush_postexec")),
        *((User, name, hear) for name in ("before_update", "after_update")),
    ]
    for listener in listeners:
        event.listen(*listener)
    try:
        response = await log_in()
    finally:
        for listener in listeners:
            event.remove(*listener)

    assert response.status_code == HTTPStatus.OK
    assert heard == []


async def test_the_statements_of_a_login(
    sessions: async_sessionmaker[KwikAsyncSession], kind_of_store: str, log_in: LogIn
) -> None:
    """The account is read again before the session is opened, and locked after it; nothing is written to the user."""
    with captured_statements(sessions.kw["bind"].sync_engine) as statements:
        assert (await log_in()).status_code == HTTPStatus.OK

    of_the_store = {
        ON_REQUEST: ["INSERT INTO kwik_test_login_session"],
        ON_ITS_OWN: ["SELECT users.id", "INSERT INTO kwik_test_login_session"],
        IN_MEMORY: [],
    }[kind_of_store]
    again = "SELECT kwik_user.is_active, kwik_user.hashed_password"
    expected = ["SELECT users.", again, *of_the_store, again]
    assert len(statements) == len(expected)
    assert all(sent.startswith(start) for sent, start in zip(statements, expected, strict=True))
    assert [sent.endswith("FOR NO KEY UPDATE") for sent in statements] == [False] * (len(expected) - 1) + [True]


async def test_a_login_without_a_store_sends_one_statement(
    sessions: async_sessionmaker[KwikAsyncSession], log_in: LogIn
) -> None:
    """It locks nothing: the token has a mark of the password."""
    with captured_statements(sessions.kw["bind"].sync_engine) as statements:
        assert (await log_in()).status_code == HTTPStatus.OK

    assert len(statements) == 1
    assert "FOR " not in statements[0].replace("FROM", "")


async def test_a_token_without_a_store_is_for_the_password_that_was_checked(
    concurrent_client: KwikClient,
    admin_user: User,
    regular_user: User,
    monkeypatch: pytest.MonkeyPatch,
    log_in: LogIn,
) -> None:
    """The login that overlaps the change gets one, and no route takes it."""
    then(monkeypatch, users_module, "check_password", reset_by(admin_user, concurrent_client, regular_user))

    response = await log_in()

    assert response.status_code == HTTPStatus.OK
    headers = {"Authorization": f"Bearer {response.json()['access_token']}"}
    assert (await concurrent_client.get(ME_URL, headers=headers)).status_code == HTTPStatus.UNAUTHORIZED


@pytest.mark.usefixtures("kind_of_store")
async def test_a_session_that_reads_from_a_replica(
    concurrent_client: KwikClient, sessions: async_sessionmaker[KwikAsyncSession], log_in: LogIn
) -> None:
    """The row is locked in the primary database, also when nothing but a flush goes there."""
    primary = sessions.kw["bind"]
    replica = primary.execution_options(postgresql_readonly=True)

    class RoutingSession(KwikAsyncSession.sync_session_class):
        def get_bind(self, *_: object, **__: object) -> Engine:
            return (primary if self._flushing else replica).sync_engine

    concurrent_client.app.state.SessionLocal = async_sessionmaker(
        class_=KwikAsyncSession, sync_session_class=RoutingSession, expire_on_commit=False
    )

    assert (await log_in()).status_code == HTTPStatus.OK


@pytest.fixture
async def limited_role(sessions: async_sessionmaker[KwikAsyncSession]) -> AsyncGenerator[str, None]:
    """Return the name of a role that may read everything in the database of the test, and change nothing."""
    name = f"kwik_test_{uuid4().hex}"
    await write(sessions, text(f"CREATE ROLE {name}"))
    await write(sessions, text(f"GRANT SELECT ON ALL TABLES IN SCHEMA public TO {name}"))
    try:
        yield name
    finally:
        await write(sessions, text(f"DROP OWNED BY {name}"))
        await write(sessions, text(f"DROP ROLE {name}"))


class LimitedSession(KwikAsyncSession.sync_session_class):
    """The sync session of an application whose requests have another role than the owner of the tables."""


@pytest.fixture(params=["policy", "privilege", "read-only", "flushes known by the method"])
async def lockless(
    request: pytest.FixtureRequest,
    concurrent_client: KwikClient,
    sessions: async_sessionmaker[KwikAsyncSession],
    limited_role: str,
) -> AsyncGenerator[None, None]:
    """Give the application a database that lets a login read the users, and not lock one, for each of the reasons."""
    await use_store(concurrent_client, sessions, IN_MEMORY)
    primary = sessions.kw["bind"]
    replica = primary.execution_options(postgresql_readonly=True)
    make = partial(async_sessionmaker, class_=KwikAsyncSession, expire_on_commit=False)

    class KnowingSession(KwikAsyncSession.sync_session_class):
        writes = False

        def flush(self, objects: object = None) -> None:
            self.writes = True
            try:
                super().flush(objects)
            finally:
                self.writes = False

        def get_bind(self, *_: object, **__: object) -> Engine:
            return (primary if self.writes else replica).sync_engine

    def limit(_session: object, _transaction: object, connection: Connection) -> None:
        connection.exec_driver_sql(f"SET LOCAL ROLE {limited_role}")

    event.listen(LimitedSession, "after_begin", limit)
    if request.param == "policy":
        for statement in (
            f"GRANT UPDATE ON users TO {limited_role}",
            "ALTER TABLE users ENABLE ROW LEVEL SECURITY",
            "CREATE POLICY everybody ON users FOR SELECT USING (true)",
            "CREATE POLICY oneself ON users FOR UPDATE USING (id = CAST(current_setting('kwik.user', true) AS int))",
        ):
            await write(sessions, text(statement))
    concurrent_client.app.state.SessionLocal = {
        "policy": make(primary, sync_session_class=LimitedSession),
        "privilege": make(primary, sync_session_class=LimitedSession),
        "read-only": make(replica),
        "flushes known by the method": make(sync_session_class=KnowingSession),
    }[request.param]
    yield
    event.remove(LimitedSession, "after_begin", limit)


@pytest.mark.usefixtures("lockless")
@pytest.mark.parametrize("changed", [False, True])
async def test_a_login_goes_on_where_the_database_does_not_let_it_lock_the_user(  # noqa: PLR0913, PLR0917
    concurrent_client: KwikClient,
    sessions: async_sessionmaker[KwikAsyncSession],
    regular_user: User,
    monkeypatch: pytest.MonkeyPatch,
    loguru_messages: list[str],
    log_in: LogIn,
    *,
    changed: bool,
) -> None:
    """One warning says what is missing. A change that was there before still counts."""
    if changed:
        this_user = update(User).where(User.id == regular_user.id)
        then(monkeypatch, users_module, "check_password", lambda: write(sessions, this_user.values(is_active=False)))

    response = await log_in()

    assert response.status_code == (HTTPStatus.UNAUTHORIZED if changed else HTTPStatus.OK)
    warnings = [message for message in loguru_messages if "not lock it" in message]
    assert len(warnings) == (0 if changed else 1)
    assert not any(regular_user.email in message for message in warnings)
    assert len(await saved(concurrent_client, regular_user)) == (0 if changed else 1)


class _CRUDUsersWithStamps(type(crud_users)):
    """A class that sets something on the user at each login, and leaves the write to the commit."""

    async def authenticate(self, *, email: str, password: str, context: MaybeUserCtx) -> User:
        """Check the password, and set the surname."""
        user = await super().authenticate(email=email, password=password, context=context)
        user.surname = STAMP
        return user


class _CRUDUsersWithNewHashes(type(crud_users)):
    """A class that hashes the password anew at each login."""

    async def authenticate(self, *, email: str, password: str, context: MaybeUserCtx) -> User:
        """Check the password, and set the new hash."""
        user = await super().authenticate(email=email, password=password, context=context)
        user.hashed_password = await hash_password(password)
        return user


class _CRUDUsersWithBetterHashes(type(crud_users)):
    """A class that hashes the password anew when it has to, and writes that past the object."""

    async def authenticate(self, *, email: str, password: str, context: MaybeUserCtx) -> User:
        """Check the password, and write the hash with the present cost over the one that was checked."""
        user = await super().authenticate(email=email, password=password, context=context)
        if not user.hashed_password.startswith(PRESENT_COST):
            table, checked = User.__table__, user.hashed_password
            statement = update(table).where(table.c.id == user.id, table.c.hashed_password == checked)
            await context.session.execute(statement.values(hashed_password=await hash_password(password)))
            # For the store that locks the user on a connection of its own.
            await context.session.commit()
        return user


@pytest.mark.real_bcrypt
@pytest.mark.usefixtures("kind_of_store")
@pytest.mark.parametrize("replaced", [_CRUDUsersWithStamps, _CRUDUsersWithNewHashes, _CRUDUsersWithBetterHashes])
async def test_a_replaced_method_may_write_to_the_user(
    sessions: async_sessionmaker[KwikAsyncSession],
    regular_user: User,
    monkeypatch: pytest.MonkeyPatch,
    log_in: LogIn,
    replaced: type,
) -> None:
    """The login keeps what it has written, and does not take it for a change by somebody else."""
    cheap = bcrypt.hashpw(OLD_PASSWORD.encode(), bcrypt.gensalt(LOW_COST)).decode()
    await write(sessions, update(User).where(User.id == regular_user.id).values(hashed_password=cheap))
    monkeypatch.setattr(crud_users, "__class__", replaced)

    async with asyncio.timeout(WAIT_LIMIT):
        assert (await log_in()).status_code == HTTPStatus.OK

    async with sessions() as session:
        user = await session.get(User, regular_user.id)
    assert (user.surname == STAMP) is (replaced is _CRUDUsersWithStamps)
    assert (user.hashed_password == cheap) is (replaced is _CRUDUsersWithStamps)
    assert verify_password(OLD_PASSWORD, user.hashed_password)


class _CRUDUsersOfTheHandbook(type(crud_users)):
    """A class that writes a new hash only over the one that was checked, as the handbook says."""

    async def authenticate(self, *, email: str, password: str, context: MaybeUserCtx) -> User:
        """Check the password, and write the new hash."""
        user = await super().authenticate(email=email, password=password, context=context)
        statement = update(User).where(User.id == user.id, User.hashed_password == user.hashed_password)
        await context.session.execute(statement.values(hashed_password=await hash_password(password)))
        await context.session.commit()
        return user


@pytest.mark.real_bcrypt
@pytest.mark.usefixtures("kind_of_store")
@pytest.mark.parametrize("changed", [False, True])
async def test_a_new_hash_does_not_replace_a_new_password(  # noqa: PLR0913, PLR0917
    concurrent_client: KwikClient,
    sessions: async_sessionmaker[KwikAsyncSession],
    admin_user: User,
    regular_user: User,
    monkeypatch: pytest.MonkeyPatch,
    log_in: LogIn,
    *,
    changed: bool,
) -> None:
    """The login with the old password is refused then, and the new password stays."""
    monkeypatch.setattr(crud_users, "__class__", _CRUDUsersOfTheHandbook)
    if changed:
        then(monkeypatch, users_module, "check_password", reset_by(admin_user, concurrent_client, regular_user))

    response = await log_in()

    assert response.status_code == (HTTPStatus.UNAUTHORIZED if changed else HTTPStatus.OK)
    async with sessions() as session:
        after = (await session.get(User, regular_user.id)).hashed_password
    assert after != regular_user.hashed_password
    assert verify_password(NEW_PASSWORD if changed else OLD_PASSWORD, after)


@pytest.mark.real_bcrypt
async def test_two_logins_that_both_write_a_new_hash_succeed(  # noqa: PLR0913, PLR0917
    concurrent_client: KwikClient,
    sessions: async_sessionmaker[KwikAsyncSession],
    kind_of_store: str,
    regular_user: User,
    monkeypatch: pytest.MonkeyPatch,
    log_in: LogIn,
) -> None:
    """The first finds the hash of the second, checks the password with it, and is right."""
    monkeypatch.setattr(crud_users, "__class__", _CRUDUsersWithNewHashes)
    second = Meanwhile(sessions, log_in)
    then(monkeypatch, CLASSES[kind_of_store], "create", second)

    first = await log_in()

    assert first.status_code == (await second.response()).status_code == HTTPStatus.OK
    assert len(await usable(concurrent_client, regular_user)) == TWO_LOGINS


@pytest.mark.usefixtures("kind_of_store")
@pytest.mark.parametrize(("case", "checks"), [("right", 1), ("wrong", 1), ("changed meanwhile", 2)])
async def test_only_a_password_that_was_right_is_checked_again(  # noqa: PLR0913, PLR0917
    concurrent_client: KwikClient,
    admin_user: User,
    regular_user: User,
    monkeypatch: pytest.MonkeyPatch,
    case: str,
    checks: int,
) -> None:
    """A wrong one costs whoever guesses what it did, and a class that counts the attempts counts each."""
    asked: list[str] = []

    class Counting(type(crud_users)):
        async def authenticate(self, *, email: str, password: str, context: MaybeUserCtx) -> User:
            asked.append(password)
            return await super().authenticate(email=email, password=password, context=context)

    monkeypatch.setattr(crud_users, "__class__", Counting)
    if case == "changed meanwhile":
        then(monkeypatch, users_module, "check_password", reset_by(admin_user, concurrent_client, regular_user))
    password = NEW_PASSWORD if case == "wrong" else OLD_PASSWORD

    response = await concurrent_client.post(LOGIN_URL, data={"username": regular_user.email, "password": password})

    assert response.status_code == (HTTPStatus.OK if case == "right" else HTTPStatus.UNAUTHORIZED)
    assert asked == [password] * checks


def beginning_with(sessions: async_sessionmaker[KwikAsyncSession], *statements: str) -> async_sessionmaker:
    """Return a factory of sessions like `sessions` that send the statements at the beginning of each transaction."""

    class PreparedSession(KwikAsyncSession.sync_session_class):
        """A class of its own, so that the listener goes with it."""

    def prepare(_session: object, _transaction: object, connection: Connection) -> None:
        for statement in statements:
            connection.exec_driver_sql(statement)

    event.listen(PreparedSession, "after_begin", prepare)
    return async_sessionmaker(**sessions.kw | {"class_": KwikAsyncSession, "sync_session_class": PreparedSession})


class _CRUDUsersWithASetting(type(crud_users)):
    """A class that says for the rest of the transaction who has logged in."""

    async def authenticate(self, *, email: str, password: str, context: MaybeUserCtx) -> User:
        """Check the password, and make the setting."""
        user = await super().authenticate(email=email, password=password, context=context)
        await context.session.execute(select(func.set_config("kwik.user", str(user.id), True)))  # noqa: FBT003
        return user


async def test_a_setting_of_a_replaced_method_lasts_until_the_commit(
    concurrent_client: KwikClient,
    sessions: async_sessionmaker[KwikAsyncSession],
    limited_role: str,
    monkeypatch: pytest.MonkeyPatch,
    log_in: LogIn,
) -> None:
    """A policy on the table of the sessions may need it when the store saves one."""
    await use_store(concurrent_client, sessions, ON_REQUEST)
    table = SessionRow.__tablename__
    for statement in (
        f"GRANT UPDATE ON users TO {limited_role}",
        f"GRANT SELECT, INSERT ON {table} TO {limited_role}",
        f"ALTER TABLE {table} ENABLE ROW LEVEL SECURITY",
        f"CREATE POLICY own ON {table} USING (CAST(user_id AS text) = current_setting('kwik.user', true))",
    ):
        await write(sessions, text(statement))
    concurrent_client.app.state.SessionLocal = beginning_with(sessions, f"SET LOCAL ROLE {limited_role}")
    monkeypatch.setattr(crud_users, "__class__", _CRUDUsersWithASetting)

    assert (await log_in()).status_code == HTTPStatus.OK

    async with sessions() as session:
        assert len((await session.scalars(select(SessionRow))).all()) == 1


class _CRUDUsersWithALock(type(crud_users)):
    """A class that lets one login of each user go on at a time."""

    async def authenticate(self, *, email: str, password: str, context: MaybeUserCtx) -> User:
        """Check the password, and take a lock for the user until the commit."""
        user = await super().authenticate(email=email, password=password, context=context)
        await context.session.execute(select(func.pg_advisory_xact_lock(user.id)))
        return user


class OneSessionStore(RequestStore):
    """A store that ends the other sessions of a user who logs in."""

    async def create(self, session: AuthSession) -> None:
        """Revoke what the user has, and add the row."""
        await self.revoke_user(session.user_id, at=session.created_at)
        await super().create(session)


async def test_a_lock_of_a_replaced_method_lasts_until_the_commit(
    concurrent_client: KwikClient,
    sessions: async_sessionmaker[KwikAsyncSession],
    regular_user: User,
    monkeypatch: pytest.MonkeyPatch,
    log_in: LogIn,
) -> None:
    """With it a store keeps each user to one session, also when two logins come at once."""
    await use_store(concurrent_client, sessions, ON_REQUEST)
    concurrent_client.app.state.auth_session_store_factory = lambda _request, session, _settings: OneSessionStore(
        session
    )
    monkeypatch.setattr(crud_users, "__class__", _CRUDUsersWithALock)
    second = Meanwhile(sessions, log_in)
    then(monkeypatch, OneSessionStore, "create", second)

    first = await log_in()

    assert first.status_code == (await second.response()).status_code == HTTPStatus.OK
    assert len(await usable(concurrent_client, regular_user)) == 1


@pytest.mark.parametrize("may_update", [True, False])
@pytest.mark.parametrize("place", ["a view", "the search path", "a translated schema"])
async def test_the_users_may_be_elsewhere(  # noqa: PLR0913, PLR0917
    concurrent_client: KwikClient,
    sessions: async_sessionmaker[KwikAsyncSession],
    limited_role: str,
    loguru_messages: list[str],
    log_in: LogIn,
    place: str,
    *,
    may_update: bool,
) -> None:
    """Whether the login may lock the user is asked of what its statement reads, whatever that is and is called."""
    await use_store(concurrent_client, sessions, IN_MEMORY)
    schema = '"Our Users"'
    if place == "a view":
        # The view has the name, and its owner the right to the table under it.
        moves = ["ALTER TABLE users RENAME TO people", "CREATE VIEW users AS SELECT * FROM people"]
        relation = "users"
    else:
        # Another table with the name, for which the answer would be the wrong one.
        moves = [f"CREATE SCHEMA {schema}", f"ALTER TABLE users SET SCHEMA {schema}", "CREATE TABLE users (id int)"]
        moves += [f"GRANT USAGE ON SCHEMA {schema} TO {limited_role}"]
        moves += [] if may_update else [f"GRANT UPDATE ON public.users TO {limited_role}"]
        relation = f"{schema}.users"
    rights = "SELECT, UPDATE" if may_update else "SELECT"
    for statement in (*moves, f"GRANT {rights} ON {relation} TO {limited_role}"):
        await write(sessions, text(statement))
    path = [f"SET LOCAL search_path TO {schema}, public"] if place == "the search path" else []
    requests = beginning_with(sessions, *path, f"SET LOCAL ROLE {limited_role}")
    engine = sessions.kw["bind"]
    if place == "a translated schema":
        requests.configure(bind=engine.execution_options(schema_translate_map={None: "Our Users"}))
    concurrent_client.app.state.SessionLocal = requests

    with captured_statements(engine.sync_engine) as statements:
        assert (await log_in()).status_code == HTTPStatus.OK

    assert any(sent.endswith("FOR NO KEY UPDATE") for sent in statements) is may_update
    assert len([message for message in loguru_messages if "not lock it" in message]) == (0 if may_update else 1)


class _CRUDUsersWithInactive(type(crud_users)):
    """A class that lets inactive users log in."""

    async def authenticate(self, *, email: str, password: str, context: MaybeUserCtx) -> User:  # noqa: ARG002
        """Return the user."""
        return await self.get_by_email(email=email, context=context)


@pytest.mark.usefixtures("kind_of_store")
async def test_a_user_who_was_inactive_before_is_not_deactivated_meanwhile(
    sessions: async_sessionmaker[KwikAsyncSession], regular_user: User, monkeypatch: pytest.MonkeyPatch, log_in: LogIn
) -> None:
    """Whether they may log in is for the class of the application to say."""
    await write(sessions, update(User).where(User.id == regular_user.id).values(is_active=False))
    monkeypatch.setattr(crud_users, "__class__", _CRUDUsersWithInactive)

    assert (await log_in()).status_code == HTTPStatus.OK


async def bearer_of(client: KwikClient, settings: BaseKwikSettings) -> dict[str, str]:
    """Log the administrator in, and return the header of their requests."""
    login = {"username": settings.FIRST_SUPERUSER, "password": settings.FIRST_SUPERUSER_PASSWORD}
    token = (await client.post(LOGIN_URL, data=login)).json()["access_token"]
    return {"Authorization": f"Bearer {token}"}


async def make_administrator(sessions: async_sessionmaker[KwikAsyncSession], admin: User, user: User) -> None:
    """Give the user the role of the administrator, whose password they can then change."""
    async with sessions.begin() as session:
        role_id = await session.scalar(select(UserRole.role_id).where(UserRole.user_id == admin.id))
        session.add(UserRole(user_id=user.id, role_id=role_id, creator_user_id=admin.id))


@pytest.mark.parametrize("moment", ["before the store has it", "after that", "not committed"])
async def test_an_impersonation_needs_the_session_of_now(  # noqa: PLR0913, PLR0917
    concurrent_client: KwikClient,
    sessions: async_sessionmaker[KwikAsyncSession],
    kind_of_store: str,
    settings: BaseKwikSettings,
    admin_user: User,
    regular_user: User,
    monkeypatch: pytest.MonkeyPatch,
    moment: str,
) -> None:
    """A change of the password ends the session of the impersonator, and with it each one that was opened from it."""
    headers = await bearer_of(concurrent_client, settings)
    await make_administrator(sessions, admin_user, regular_user)

    def send() -> Awaitable[httpx2.Response]:
        return concurrent_client.post(IMPERSONATE_URL, params={"user_id": regular_user.id}, headers=headers)

    change = reset_by(regular_user, concurrent_client, admin_user)
    if moment == "not committed":
        meanwhile = Meanwhile(sessions, send)
        then(monkeypatch, users_endpoints, "_revoke_user_sessions", meanwhile)
        changed, response = await change(), await meanwhile.response()
    else:
        meanwhile = Meanwhile(sessions, change)
        before = moment == "before the store has it"
        owner, name = (login_endpoints, "forbid_privilege_escalation") if before else (CLASSES[kind_of_store], "create")
        then(monkeypatch, owner, name, meanwhile)
        response, changed = await send(), await meanwhile.response()

    assert changed.status_code == HTTPStatus.OK
    assert response.status_code == HTTPStatus.UNAUTHORIZED
    assert response.headers["WWW-Authenticate"] == INVALID_TOKEN
    children = [one for one in await usable(concurrent_client, regular_user) if one.impersonator_user_id is not None]
    assert children == []


async def test_who_stops_impersonating_needs_the_password_of_now(  # noqa: PLR0913, PLR0917
    concurrent_client: KwikClient,
    sessions: async_sessionmaker[KwikAsyncSession],
    kind_of_store: str,
    settings: BaseKwikSettings,
    admin_user: User,
    regular_user: User,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """The session that the impersonator gets back is one of their own, which a change of their password ends."""
    child = await concurrent_client.post(
        IMPERSONATE_URL, params={"user_id": regular_user.id}, headers=await bearer_of(concurrent_client, settings)
    )
    await make_administrator(sessions, admin_user, regular_user)
    change = Meanwhile(sessions, reset_by(regular_user, concurrent_client, admin_user))
    then(monkeypatch, CLASSES[kind_of_store], "create", change)

    response = await concurrent_client.post(
        STOP_URL, headers={"Authorization": f"Bearer {child.json()['access_token']}"}
    )

    assert (await change.response()).status_code == HTTPStatus.OK
    assert response.status_code == HTTPStatus.UNAUTHORIZED
    assert response.headers["WWW-Authenticate"] == INVALID_TOKEN
    assert await usable(concurrent_client, admin_user) == []
