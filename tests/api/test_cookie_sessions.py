"""
Sessions in a cookie for people outside ``users``: an application with members, and a table for their sessions.

Three objects of `CookieSessions` have a table each: one has both limits, and the others have one of them. The clock is
that of the tests.
"""

from __future__ import annotations

import asyncio
import hashlib
from datetime import UTC, datetime, timedelta
from http import HTTPStatus
from typing import TYPE_CHECKING, Annotated, Any

import pytest
from fastapi import APIRouter, Depends, Request, Response, WebSocket
from fastapi.responses import JSONResponse
from sqlalchemy import ForeignKey, func, select, text, update
from sqlalchemy.orm import DeclarativeBase, Mapped, mapped_column
from starlette.testclient import TestClient

from kwik.applications import Kwik
from kwik.auth import CookieSessionColumns, CookieSessions, cookie_sessions
from kwik.dependencies import Session  # noqa: TC001 - FastAPI resolves annotations at runtime
from kwik.exceptions import DuplicatedEntityError
from kwik.models import User
from kwik.routers import RouteAccess, route_access
from tests.support import WAIT_LIMIT, running

if TYPE_CHECKING:
    from collections.abc import Callable

    from sqlalchemy import ColumnElement
    from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker

    from kwik.settings import BaseKwikSettings
    from kwik.testing.client import KwikClient

API = "/api/v1"
IDLE = timedelta(minutes=30)
LIFETIME = timedelta(hours=12)
SECOND = timedelta(seconds=1)
# When the use is written again.
INTERVAL = IDLE / 30
FOUR_HUNDRED_DAYS = timedelta(days=400)
CROSS_SITE = {"Sec-Fetch-Site": "cross-site"}
TOKEN_LENGTH = 43
FAST_REQUESTS = 20
SOMEBODY, SOMEBODY_ELSE = 1, 2
ADDRESS = "203.0.113.7"


class MemberBase(DeclarativeBase):
    """The base of the tables below, which only the databases of these tests have."""


class Member(MemberBase):
    """Somebody who signs in and is no user."""

    __tablename__ = "kwik_test_members"

    id: Mapped[int] = mapped_column(primary_key=True)


class MemberSession(CookieSessionColumns, MemberBase):
    """The sessions with both limits."""

    __tablename__ = "kwik_test_member_sessions"

    member_id: Mapped[int] = mapped_column(ForeignKey(Member.id))
    address: Mapped[str | None]


class IdleSession(CookieSessionColumns, MemberBase):
    """The sessions that end when nobody uses them."""

    __tablename__ = "kwik_test_idle_sessions"

    member_id: Mapped[int]


class FixedSession(CookieSessionColumns, MemberBase):
    """The sessions that end at a fixed time."""

    __tablename__ = "kwik_test_fixed_sessions"

    member_id: Mapped[int]


member_sessions = CookieSessions(MemberSession, cookie="__Host-member", idle=IDLE, lifetime=LIFETIME)
idle_sessions = CookieSessions(IdleSession, cookie="idle", path=f"{API}/idle", idle=IDLE)
fixed_sessions = CookieSessions(FixedSession, cookie="fixed", lifetime=LIFETIME)

CurrentMember = Annotated[MemberSession, Depends(member_sessions.current)]
members_router = APIRouter(prefix="/members")


@members_router.post("/login")
async def log_in(member_id: int, request: Request, response: Response, session: Session) -> str:
    """Open a session with a column of the application."""
    return (await member_sessions.open(request, response, session, member_id=member_id, address=ADDRESS)).key


@members_router.post("/login-and-fail")
async def log_in_and_fail(request: Request, response: Response, session: Session) -> None:
    """Open a session and refuse the request."""
    await member_sessions.open(request, response, session, member_id=SOMEBODY)
    raise DuplicatedEntityError


@members_router.post("/login-with-key")
async def log_in_with_key(request: Request, response: Response, session: Session) -> None:
    """Try to choose the key."""
    await member_sessions.open(request, response, session, member_id=SOMEBODY, key="mine")


@members_router.post("/login-with-own-response")
async def log_in_with_own_response(request: Request, session: Session) -> Response:
    """Return a response that the route has made."""
    response = JSONResponse({})
    await member_sessions.open(request, response, session, member_id=SOMEBODY)
    return response


@members_router.get("/me")
@members_router.post("/me")
async def me(row: CurrentMember) -> int:
    """Say who is signed in."""
    return row.member_id


@members_router.get("/fail")
async def fail(_row: CurrentMember) -> None:
    """Refuse the request after the session was found."""
    raise DuplicatedEntityError


@members_router.get("/slow")
async def slow(request: Request, row: CurrentMember) -> int:
    """Wait until the test says so."""
    request.app.state.slow_is_here.set()
    async with asyncio.timeout(WAIT_LIMIT):
        await request.app.state.go_on.wait()
    return row.member_id


@members_router.get("/transaction")
async def transaction(_row: CurrentMember, session: Session) -> bool:
    """Say whether the route begins inside a transaction."""
    return session.in_transaction()


async def query_first(session: Session) -> None:
    """Begin a transaction before the session is looked for."""
    await session.execute(select(func.now()))


@members_router.get("/query-first", dependencies=[Depends(query_first)])
async def after_a_query(_row: CurrentMember, session: Session) -> bool:
    """Say whether the transaction goes on."""
    return session.in_transaction()


@members_router.get("/query-first-and-slow", dependencies=[Depends(query_first)])
async def slow_after_a_query(request: Request, row: CurrentMember) -> int:
    """Wait inside the transaction."""
    return await slow(request, row)


@members_router.get("/query-first-and-fail", dependencies=[Depends(query_first)])
async def fail_after_a_query(_row: CurrentMember) -> None:
    """Refuse the request inside the transaction."""
    raise DuplicatedEntityError


@members_router.get("/by-hand")
async def by_hand(request: Request, session: Session) -> int:
    """Ask for the session without the dependency."""
    return (await member_sessions.current(request, session)).member_id


@members_router.post("/logout")
async def log_out(request: Request, response: Response, session: Session) -> int | None:
    """End the session, and say whose it was."""
    row = await member_sessions.close(request, response, session)
    return None if row is None else row.member_id


@members_router.post("/new-password")
async def new_password(row: CurrentMember, session: Session, *, keep: bool = True) -> int:
    """End the other sessions of the member."""
    condition = MemberSession.member_id == row.member_id
    return await member_sessions.close_all(session, condition, keep=row if keep else None)


@members_router.websocket("/socket")
async def socket(_socket: WebSocket, _row: CurrentMember) -> None:
    """Never run."""


def routes_of(sessions: CookieSessions[Any], prefix: str) -> APIRouter:
    """Return a login and a route for somebody who is signed in."""
    router = APIRouter(prefix=prefix)

    @router.post("/login")
    async def log_in(request: Request, response: Response, session: Session) -> str:
        return (await sessions.open(request, response, session, member_id=SOMEBODY)).key

    # A default, since FastAPI cannot resolve a name of this function in an annotation.
    @router.get("/me")
    async def me(row: Any = Depends(sessions.current)) -> int:  # noqa: ANN401, B008, FAST002
        return row.member_id

    return router


@pytest.fixture(scope="session")
def kwik_app(settings: BaseKwikSettings) -> Kwik:
    """Send the requests of the tests to an application with members."""
    router = APIRouter()
    router.include_router(members_router)
    router.include_router(routes_of(idle_sessions, "/idle"))
    router.include_router(routes_of(fixed_sessions, "/fixed"))
    return Kwik(settings=settings, api_router=router)


class Clock:
    """The time that the sessions see."""

    def __init__(self) -> None:
        """Begin now."""
        self.now = datetime.now(UTC).replace(microsecond=0)

    def pass_by(self, time: timedelta) -> None:
        """Go on."""
        self.now += time


@pytest.fixture
def clock(monkeypatch: pytest.MonkeyPatch) -> Clock:
    """Return a clock that the test moves."""
    clock = Clock()
    monkeypatch.setattr(cookie_sessions, "_now", lambda: clock.now)
    return clock


async def prepare(client: KwikClient) -> async_sessionmaker[AsyncSession]:
    """Create the tables and two members, and return the sessions of the application."""
    sessions = client.app.state.SessionLocal
    async with sessions.begin() as session:
        await (await session.connection()).run_sync(MemberBase.metadata.create_all)
        session.add_all([Member(id=SOMEBODY), Member(id=SOMEBODY_ELSE)])
    return sessions


@pytest.fixture
async def sessions(client: KwikClient, clock: Clock) -> async_sessionmaker[AsyncSession]:  # noqa: ARG001 - the clock
    """Return the sessions of the application, on a connection that the test rolls back."""
    return await prepare(client)


async def sign_in(client: KwikClient, member_id: int = SOMEBODY) -> str:
    """Open a session, and return its key."""
    response = await client.post(f"{API}/members/login", params={"member_id": member_id})
    assert response.status_code == HTTPStatus.OK
    return response.json()


async def row_of(sessions: async_sessionmaker[AsyncSession], key: str) -> MemberSession:
    """Read the row of a session."""
    async with sessions() as session:
        return (await session.scalars(select(MemberSession).where(MemberSession.key == key))).one()


async def rows(sessions: async_sessionmaker[AsyncSession], *where: ColumnElement[bool]) -> set[str]:
    """Return the keys of the sessions that fit."""
    async with sessions() as session:
        return set(await session.scalars(select(MemberSession.key).where(*where)))


async def answer(client: KwikClient, path: str = "/members/me", **arguments: Any) -> int:  # noqa: ANN401 - of httpx
    """Return the status of a GET."""
    return (await client.get(f"{API}{path}", **arguments)).status_code


class TestConstructor:
    """What is refused where it is written."""

    @pytest.mark.parametrize("model", [User, Member, CookieSessionColumns, MemberSession.__table__, None])
    def test_a_model_without_the_columns(self, model: Any) -> None:  # noqa: ANN401 - what is wrong
        """It says which columns it needs."""
        with pytest.raises(TypeError, match=r"^model must be a mapped class with the columns of CookieSessionColumns"):
            CookieSessions(model, cookie="member", idle=IDLE)

    @pytest.mark.parametrize(
        ("arguments", "match"),
        [
            ({"idle": None}, "idle"),
            ({"idle": timedelta(0)}, "idle"),
            ({"lifetime": -SECOND}, "lifetime"),
            ({"path": "members"}, "path"),
            ({"path": ""}, "path"),
            ({"path": "/; Domain=example.com"}, "path"),
            ({"cookie": "my member"}, "name"),
            ({"cookie": ""}, "name"),
            ({"cookie": "__Host-member", "path": "/members"}, "__Host-"),
            ({"cookie": "__host-member", "path": "/members"}, "__Host-"),
        ],
    )
    def test_values_that_make_no_session(self, arguments: dict[str, Any], match: str) -> None:
        """No limit, one that is over at once, or a cookie that no browser keeps."""
        with pytest.raises(ValueError, match=match):
            CookieSessions(MemberSession, **{"cookie": "member", "idle": IDLE, **arguments})


class TestOpen:
    """A login."""

    async def test_the_row_and_the_cookie(
        self, client: KwikClient, sessions: async_sessionmaker[AsyncSession], clock: Clock
    ) -> None:
        """The table has a hash, the times and the columns of the application, and the browser has the token."""
        response = await client.post(f"{API}/members/login", params={"member_id": SOMEBODY})
        pair, *attributes = response.headers["set-cookie"].split("; ")
        name, _, token = pair.partition("=")
        assert name == "__Host-member"
        assert len(token) >= TOKEN_LENGTH
        age = f"Max-Age={int(LIFETIME.total_seconds())}"
        assert sorted(attributes) == ["HttpOnly", age, "Path=/", "SameSite=strict", "Secure"]

        row = await row_of(sessions, response.json())
        assert row.key == hashlib.sha256(token.encode()).hexdigest()
        assert (row.created_at, row.last_seen_at, row.expires_at) == (clock.now, clock.now, clock.now + LIFETIME)
        assert (row.revoked_at, row.member_id, row.address) == (None, SOMEBODY, ADDRESS)

    @pytest.mark.usefixtures("sessions")
    async def test_a_cookie_without_a_lifetime(self, client: KwikClient) -> None:
        """It lasts as long as a browser keeps one, and has the path of its object."""
        response = await client.post(f"{API}/idle/login")
        attributes = set(response.headers["set-cookie"].split("; "))
        assert {f"Max-Age={int(FOUR_HUNDRED_DAYS.total_seconds())}", f"Path={API}/idle"} <= attributes

    @pytest.mark.parametrize("member_id", [SOMEBODY, SOMEBODY_ELSE])
    async def test_the_session_before(
        self, client: KwikClient, sessions: async_sessionmaker[AsyncSession], clock: Clock, member_id: int
    ) -> None:
        """What the browser had ends, whoever it was, so a token that somebody has planted is worth nothing."""
        first = await sign_in(client, member_id)
        clock.pass_by(SECOND)
        second = await sign_in(client)
        assert (await row_of(sessions, first)).revoked_at == clock.now
        assert (await row_of(sessions, second)).revoked_at is None
        assert await answer(client) == HTTPStatus.OK

    async def test_a_page_of_another_origin(
        self, client: KwikClient, sessions: async_sessionmaker[AsyncSession]
    ) -> None:
        """It cannot sign anybody in, and does not end a session either."""
        await sign_in(client)
        response = await client.post(f"{API}/members/login", params={"member_id": SOMEBODY_ELSE}, headers=CROSS_SITE)
        assert response.status_code == HTTPStatus.FORBIDDEN
        assert "set-cookie" not in response.headers
        assert len(await rows(sessions, MemberSession.revoked_at.is_(None))) == 1

    async def test_a_route_that_fails(self, client: KwikClient, sessions: async_sessionmaker[AsyncSession]) -> None:
        """Nobody is signed in then, and whoever was still is."""
        key = await sign_in(client)
        response = await client.post(f"{API}/members/login-and-fail")
        assert response.status_code == HTTPStatus.CONFLICT
        assert "set-cookie" not in response.headers
        assert await rows(sessions, MemberSession.revoked_at.is_(None)) == {key}
        assert len(await rows(sessions)) == 1

    @pytest.mark.usefixtures("sessions")
    async def test_a_column_of_kwik(self, client: KwikClient) -> None:
        """An application cannot choose the key or the times."""
        with pytest.raises(TypeError, match="key"):
            await client.post(f"{API}/members/login-with-key")

    @pytest.mark.usefixtures("sessions")
    async def test_a_response_of_the_route(self, client: KwikClient) -> None:
        """The cookie is on the response that the route returns."""
        await client.post(f"{API}/members/login-with-own-response")
        assert await answer(client) == HTTPStatus.OK


class TestCurrent:
    """Who is signed in."""

    @pytest.mark.usefixtures("sessions")
    async def test_somebody_who_is_not(self, client: KwikClient) -> None:
        """No cookie, one that names nothing, and that of another object: a 401 without a challenge."""
        await client.post(f"{API}/fixed/login")
        other = client.cookies["fixed"]
        for cookies in ({}, {"Cookie": "__Host-member=unknown"}, {"Cookie": f"__Host-member={other}"}):
            client.cookies.clear()
            response = await client.get(f"{API}/members/me", headers=cookies)
            assert response.status_code == HTTPStatus.UNAUTHORIZED
            assert response.json() == {"detail": "Not signed in"}
            assert "WWW-Authenticate" not in response.headers

    async def test_a_session_that_was_revoked(
        self, client: KwikClient, sessions: async_sessionmaker[AsyncSession], clock: Clock
    ) -> None:
        """It works no more."""
        await sign_in(client)
        async with sessions.begin() as session:
            await session.execute(update(MemberSession).values(revoked_at=clock.now))
        assert await answer(client) == HTTPStatus.UNAUTHORIZED

    @pytest.mark.parametrize(
        ("prefix", "limit"),
        [("/members", IDLE), ("/idle", IDLE), ("/fixed", LIFETIME)],
    )
    @pytest.mark.usefixtures("sessions")
    async def test_the_limit(self, client: KwikClient, clock: Clock, prefix: str, limit: timedelta) -> None:
        """It works until a second before the first of its limits, and no longer than that."""
        for time, status in ((limit - SECOND, HTTPStatus.OK), (limit, HTTPStatus.UNAUTHORIZED)):
            await client.post(f"{API}{prefix}/login", params={"member_id": SOMEBODY})
            clock.pass_by(time)
            assert await answer(client, f"{prefix}/me") == status

    async def test_a_session_that_ends_sooner(
        self, client: KwikClient, sessions: async_sessionmaker[AsyncSession], clock: Clock
    ) -> None:
        """An application can set an end for one session, also where the others have none."""
        await client.post(f"{API}/idle/login")
        async with sessions.begin() as session:
            await session.execute(update(IdleSession).values(expires_at=clock.now + SECOND))
        assert await answer(client, "/idle/me") == HTTPStatus.OK
        clock.pass_by(SECOND)
        assert await answer(client, "/idle/me") == HTTPStatus.UNAUTHORIZED

    @pytest.mark.parametrize(("prefix", "ends"), [("/members", True), ("/idle", False)])
    @pytest.mark.usefixtures("sessions")
    async def test_a_session_in_use(self, client: KwikClient, clock: Clock, prefix: str, *, ends: bool) -> None:
        """It goes on, until the lifetime is over where there is one."""
        await client.post(f"{API}{prefix}/login", params={"member_id": SOMEBODY})
        opened, step = clock.now, timedelta(minutes=20)
        while clock.now + step < opened + LIFETIME:
            clock.pass_by(step)
            assert await answer(client, f"{prefix}/me") == HTTPStatus.OK
        clock.pass_by(step)
        assert await answer(client, f"{prefix}/me") == (HTTPStatus.UNAUTHORIZED if ends else HTTPStatus.OK)

    async def test_when_the_use_is_written(
        self,
        client: KwikClient,
        sessions: async_sessionmaker[AsyncSession],
        clock: Clock,
        count_statements: Callable[[], int],
    ) -> None:
        """After a thirtieth of the time, and not at each request. It costs one statement, and the write another one."""
        key = await sign_in(client)
        opened = clock.now
        for time, written, statements in ((INTERVAL - SECOND, opened, 1), (SECOND, opened + INTERVAL, 2)):
            clock.pass_by(time)
            before = count_statements()
            assert await answer(client) == HTTPStatus.OK
            assert count_statements() - before == statements
            assert (await row_of(sessions, key)).last_seen_at == written

    async def test_no_use_without_the_limit(
        self,
        client: KwikClient,
        sessions: async_sessionmaker[AsyncSession],
        clock: Clock,
        count_statements: Callable[[], int],
    ) -> None:
        """With a lifetime alone the time stays that of the login."""
        await client.post(f"{API}/fixed/login")
        opened = clock.now
        clock.pass_by(LIFETIME - SECOND)
        before = count_statements()
        assert await answer(client, "/fixed/me") == HTTPStatus.OK
        assert count_statements() - before == 1
        async with sessions() as session:
            assert await session.scalar(select(FixedSession.last_seen_at)) == opened

    async def test_a_route_that_fails(
        self, client: KwikClient, sessions: async_sessionmaker[AsyncSession], clock: Clock
    ) -> None:
        """It has used the session too."""
        key = await sign_in(client)
        clock.pass_by(INTERVAL)
        assert await answer(client, "/members/fail") == HTTPStatus.CONFLICT
        assert (await row_of(sessions, key)).last_seen_at == clock.now

    @pytest.mark.parametrize("time", [SECOND, INTERVAL])
    @pytest.mark.usefixtures("sessions")
    async def test_the_transaction_of_the_route(self, client: KwikClient, clock: Clock, time: timedelta) -> None:
        """The route begins outside of one, and one that was there before goes on."""
        await sign_in(client)
        clock.pass_by(time)
        assert (await client.get(f"{API}/members/transaction")).json() is False
        clock.pass_by(time)
        assert (await client.get(f"{API}/members/query-first")).json() is True

    @pytest.mark.usefixtures("sessions")
    async def test_by_hand(self, client: KwikClient) -> None:
        """A route can call it, as one that takes a user or a member."""
        assert await answer(client, "/members/by-hand") == HTTPStatus.UNAUTHORIZED
        await sign_in(client)
        assert (await client.get(f"{API}/members/by-hand")).json() == SOMEBODY

    @pytest.mark.parametrize("path", ["slow", "query-first-and-slow"])
    async def test_nobody_waits_for_a_slow_route(self, concurrent_client: KwikClient, clock: Clock, path: str) -> None:
        """The use is written and committed before the route runs, so the other requests of the person go on."""
        sessions = await prepare(concurrent_client)
        key = await sign_in(concurrent_client)
        clock.pass_by(INTERVAL)
        state = concurrent_client.app.state
        state.slow_is_here, state.go_on = asyncio.Event(), asyncio.Event()
        waiting = asyncio.create_task(concurrent_client.get(f"{API}/members/{path}"))
        try:
            async with asyncio.timeout(WAIT_LIMIT / 3):
                await state.slow_is_here.wait()
                assert (await row_of(sessions, key)).last_seen_at == clock.now
                clock.pass_by(INTERVAL)
                fast = await asyncio.gather(*(answer(concurrent_client) for _ in range(FAST_REQUESTS)))
                used = (await row_of(sessions, key)).last_seen_at
                assert (await concurrent_client.post(f"{API}/members/logout")).json() == SOMEBODY
        finally:
            state.go_on.set()
            slow_response = await waiting
        assert fast == [HTTPStatus.OK] * FAST_REQUESTS
        assert slow_response.json() == SOMEBODY
        assert used == clock.now

    async def test_a_transaction_that_goes_on(self, concurrent_client: KwikClient, clock: Clock) -> None:
        """The use is written apart from it, and counts also when it is rolled back."""
        sessions = await prepare(concurrent_client)
        key = await sign_in(concurrent_client)
        clock.pass_by(INTERVAL)
        assert await answer(concurrent_client, "/members/query-first-and-fail") == HTTPStatus.CONFLICT
        assert (await row_of(sessions, key)).last_seen_at == clock.now

    @pytest.mark.parametrize("trouble", ["no connection", "an error"])
    async def test_a_use_that_cannot_be_written(
        self,
        concurrent_client: KwikClient,
        clock: Clock,
        monkeypatch: pytest.MonkeyPatch,
        loguru_messages: list[str],
        trouble: str,
    ) -> None:
        """The request goes on, and waits for no second connection. A later one writes it."""
        sessions = await prepare(concurrent_client)
        key = await sign_in(concurrent_client)
        opened = clock.now
        clock.pass_by(INTERVAL)
        with monkeypatch.context() as patch:
            if trouble == "no connection":
                patch.setattr(cookie_sessions, "has_free_connection", lambda _pool: False)
            else:
                patch.setattr(member_sessions, "_write_of_use", lambda *_: text("SELECT 1 / 0"))
            assert await answer(concurrent_client, "/members/query-first") == HTTPStatus.OK
        assert (await row_of(sessions, key)).last_seen_at == opened
        lines = [message for message in loguru_messages if "last use" in message]
        assert len(lines) == (trouble == "an error")
        assert await answer(concurrent_client, "/members/query-first") == HTTPStatus.OK
        assert (await row_of(sessions, key)).last_seen_at == clock.now

    async def test_nobody_waits_for_whoever_holds_the_row(self, concurrent_client: KwikClient, clock: Clock) -> None:
        """As a route that changes a column of its own: the request goes on, and a later one writes the use."""
        sessions = await prepare(concurrent_client)
        key = await sign_in(concurrent_client)
        opened = clock.now
        clock.pass_by(INTERVAL)
        async with sessions.begin() as session, asyncio.timeout(WAIT_LIMIT / 3):
            await session.execute(select(MemberSession.key).with_for_update())
            assert await answer(concurrent_client) == HTTPStatus.OK
        assert (await row_of(sessions, key)).last_seen_at == opened
        assert await answer(concurrent_client) == HTTPStatus.OK
        assert (await row_of(sessions, key)).last_seen_at == clock.now


class TestGuard:
    """What a page of another origin can do, and a WebSocket."""

    async def test_every_step(self, client: KwikClient, sessions: async_sessionmaker[AsyncSession]) -> None:
        """It can read, as the browser does not show it the answer, and change nothing."""
        key = await sign_in(client)
        for path in ("me", "logout", "login?member_id=1"):
            response = await client.post(f"{API}/members/{path}", headers=CROSS_SITE)
            assert response.status_code == HTTPStatus.FORBIDDEN
        assert await answer(client, headers=CROSS_SITE) == HTTPStatus.OK
        assert await rows(sessions, MemberSession.revoked_at.is_(None)) == {key}

    async def test_a_websocket(self, settings: BaseKwikSettings) -> None:
        """It is told so, as with the other dependencies of kwik that authenticate."""
        app = Kwik(settings=settings, api_router=members_router).app
        async with running(app):
            with (
                pytest.raises(TypeError, match=r"/members/socket cannot be authenticated.*cookie session"),
                TestClient(app).websocket_connect(f"{API}/members/socket"),
            ):
                pass


class TestClose:
    """A logout, and all sessions of somebody."""

    async def test_close(self, client: KwikClient, sessions: async_sessionmaker[AsyncSession], clock: Clock) -> None:
        """The session ends, the cookie goes, and the route learns whose it was. The second time there is none."""
        key = await sign_in(client)
        token = client.cookies["__Host-member"]
        response = await client.post(f"{API}/members/logout")
        assert response.json() == SOMEBODY
        assert {"Max-Age=0", "Path=/"} <= set(response.headers["set-cookie"].split("; "))
        assert not client.cookies
        assert (await row_of(sessions, key)).revoked_at == clock.now

        clock.pass_by(SECOND)
        again = await client.post(f"{API}/members/logout", headers={"Cookie": f"__Host-member={token}"})
        assert again.json() is None
        assert "Max-Age=0" in again.headers["set-cookie"]
        assert (await row_of(sessions, key)).revoked_at == clock.now - SECOND

    async def test_close_what_was_over(
        self, client: KwikClient, sessions: async_sessionmaker[AsyncSession], clock: Clock
    ) -> None:
        """A session that has reached a limit is none any more. It is revoked, as the limit may be longer one day."""
        key = await sign_in(client)
        clock.pass_by(IDLE)
        assert (await client.post(f"{API}/members/logout")).json() is None
        assert (await row_of(sessions, key)).revoked_at == clock.now

    @pytest.mark.parametrize(("keep", "ended"), [(True, 2), (False, 3)])
    async def test_close_all(
        self,
        client: KwikClient,
        sessions: async_sessionmaker[AsyncSession],
        clock: Clock,
        *,
        keep: bool,
        ended: int,
    ) -> None:
        """What the condition finds ends, but for the one to keep. Counted is what had not ended before."""
        over = await sign_in(client)
        clock.pass_by(IDLE)
        keys = []
        for member_id in (SOMEBODY, SOMEBODY, SOMEBODY_ELSE, SOMEBODY):
            client.cookies.clear()
            keys.append(await sign_in(client, member_id))
        response = await client.post(f"{API}/members/new-password", params={"keep": keep})
        assert response.json() == ended
        left = {keys[2], keys[3]} if keep else {keys[2]}
        assert await rows(sessions, MemberSession.revoked_at.is_(None)) == left
        assert (await row_of(sessions, over)).revoked_at == clock.now
        assert await answer(client) == (HTTPStatus.OK if keep else HTTPStatus.UNAUTHORIZED)

    async def test_close_all_brings_a_row_up_to_date(
        self, client: KwikClient, sessions: async_sessionmaker[AsyncSession], clock: Clock
    ) -> None:
        """One that the database session holds knows that it has ended."""
        key = await sign_in(client)
        async with sessions() as session:
            row = await session.get_one(MemberSession, key)
            assert await member_sessions.close_all(session, func.lower(MemberSession.address) == ADDRESS) == 1
            assert row.revoked_at == clock.now

    async def test_close_all_without_a_condition(self, sessions: async_sessionmaker[AsyncSession]) -> None:
        """It would sign everybody out, so somebody has to say that."""
        async with sessions() as session:
            with pytest.raises(TypeError, match="condition"):
                await member_sessions.close_all(session)


class TestDeleteEnded:
    """The rows that nobody needs any more."""

    async def test_what_has_ended(
        self, client: KwikClient, sessions: async_sessionmaker[AsyncSession], clock: Clock
    ) -> None:
        """By a logout or by a limit, and long enough ago. A session that goes on is never deleted."""
        keep_for = timedelta(days=30)
        ended = {}
        for how in ("revoked", "idle"):
            ended[how] = await sign_in(client)
            if how == "revoked":
                await client.post(f"{API}/members/logout")
        # In use until the end of its lifetime, and ended by that.
        client.cookies.clear()
        ended["lifetime"] = await sign_in(client)
        start = clock.now
        async with sessions.begin() as session:
            statement = update(MemberSession).where(MemberSession.key == ended["lifetime"])
            await session.execute(statement.values(last_seen_at=start + LIFETIME))

        async def left_after(time: timedelta) -> set[str]:
            clock.now = start + time
            async with sessions.begin() as session:
                await member_sessions.delete_ended(session, older_than=keep_for)
            return {how for how, key in ended.items() if key in await rows(sessions)}

        assert await left_after(keep_for - SECOND) == {"revoked", "idle", "lifetime"}
        assert await left_after(keep_for) == {"idle", "lifetime"}
        assert await left_after(keep_for + IDLE - SECOND) == {"idle", "lifetime"}
        assert await left_after(keep_for + IDLE) == {"lifetime"}
        assert await left_after(keep_for + LIFETIME - SECOND) == {"lifetime"}
        client.cookies.clear()
        going_on = await sign_in(client)
        assert await left_after(keep_for + LIFETIME) == set()
        assert await rows(sessions) == {going_on}

    async def test_the_number(self, client: KwikClient, sessions: async_sessionmaker[AsyncSession]) -> None:
        """It returns how many rows are gone, which are those that have ended also when it is to keep none."""
        await sign_in(client)
        await sign_in(client)
        async with sessions() as session:
            assert await member_sessions.delete_ended(session, older_than=timedelta(0)) == 1

    async def test_a_time_to_come(self, sessions: async_sessionmaker[AsyncSession]) -> None:
        """It would delete sessions that go on."""
        async with sessions() as session:
            with pytest.raises(ValueError, match="older_than"):
                await member_sessions.delete_ended(session, older_than=-SECOND)

    @pytest.mark.parametrize("each", [idle_sessions, fixed_sessions])
    async def test_with_one_limit(self, sessions: async_sessionmaker[AsyncSession], each: CookieSessions[Any]) -> None:
        """The other one ends nothing."""
        async with sessions() as session:
            assert await each.delete_ended(session, older_than=timedelta(0)) == 0


class TestAccess:
    """What `route_access` says about the routes."""

    async def test_a_check_of_the_application(self, settings: BaseKwikSettings) -> None:
        """A route with the dependency has one, so an application starts that asks each route for one."""
        app = Kwik(settings=settings, api_router=members_router, require_declared_access=True).app
        async with running(app):
            found = route_access(app)
        assert RouteAccess(method="GET", path=f"{API}/members/me", requires="own", permissions=()) in found
        assert RouteAccess(method="POST", path=f"{API}/members/logout", requires="public", permissions=()) in found


async def test_in_plain_text(client: KwikClient, sessions: async_sessionmaker[AsyncSession]) -> None:
    """Without `Secure` the cookie loses its prefix, and works."""
    changed = client.app.state.settings.model_copy(update={"COOKIE_SECURE": False})
    client.app.state.settings = changed
    await sign_in(client)
    assert set(client.cookies) == {"member"}
    assert await answer(client) == HTTPStatus.OK
    assert (await client.post(f"{API}/members/logout")).json() == SOMEBODY
    assert await rows(sessions, MemberSession.revoked_at.is_(None)) == set()
