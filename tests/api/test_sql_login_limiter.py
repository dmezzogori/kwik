"""The login limiter that counts in a table: the rule that it shares with the one in memory, and what is its own."""

from __future__ import annotations

import asyncio
import time
from datetime import UTC, datetime, timedelta
from http import HTTPStatus
from typing import TYPE_CHECKING

import psycopg
import pytest
from fastapi import Request
from sqlalchemy import func, select, update
from sqlalchemy.ext.asyncio import async_sessionmaker
from sqlalchemy.ext.asyncio import create_async_engine as sqlalchemy_create_async_engine
from sqlalchemy.orm import DeclarativeBase

import kwik._security_core as security_core
from kwik.auth import LoginAttempt, LoginLimitColumns, SqlLoginLimiter, sql_limiter
from kwik.database import create_async_engine, create_async_session_factory
from kwik.models import User
from kwik.testing import IdentityAwareTestClient
from tests.limiter_rules import (
    ADDRESS,
    DAY,
    EMAIL,
    FAILURES,
    HOUR,
    OTHER_ADDRESS,
    OTHER_EMAIL,
    WAIT,
    LimiterRules,
    about,
    admitted,
    fail,
)
from tests.support import WAIT_LIMIT

if TYPE_CHECKING:
    import httpx2
    from fastapi import FastAPI
    from sqlalchemy.ext.asyncio import AsyncSession

    from kwik.settings import BaseKwikSettings
    from kwik.testing.client import KwikClient

LOGIN = "/api/v1/login/access-token"
OWN_PASSWORD = "/api/v1/users/me/password"
ME = "/api/v1/users/me"
WRONG = "a-wrong-password"
WRONG_CHANGE = {"old_password": WRONG, "new_password": "another-password"}
HASH_LENGTH = 64
NO_LIMIT = 10_000


class LimitBase(DeclarativeBase):
    """The base of the table below, which only the databases of these tests have."""


class LimitRow(LoginLimitColumns, LimitBase):
    """The counts, as an application declares them."""

    __tablename__ = "kwik_test_login_limits"


class SqlBench:
    """A limiter with its table, on which time passes when a test moves the rows back."""

    def __init__(self, app: FastAPI, sessions: async_sessionmaker[AsyncSession]) -> None:
        """Take a limiter that has counted nothing."""
        self.app = app
        self.sessions = sessions
        self.login_limiter = SqlLoginLimiter(LimitRow)

    def use(self, **numbers: float) -> None:
        """Take a limiter with other numbers."""
        self.login_limiter = SqlLoginLimiter(LimitRow, **numbers)  # type: ignore[arg-type]

    def attempt(self, **of: str | None) -> LoginAttempt:
        """Return an attempt in a request to the application."""
        request = Request({"type": "http", "app": self.app, "headers": []})
        return LoginAttempt(**{"username": EMAIL, "address": ADDRESS, "request": request, **of})  # type: ignore[arg-type]

    async def pass_by(self, seconds: float) -> None:
        """Move all rows back."""
        by = timedelta(seconds=seconds)
        async with self.sessions.begin() as session:
            await session.execute(
                update(LimitRow).values(blocked_until=LimitRow.blocked_until - by, updated_at=LimitRow.updated_at - by)
            )

    async def rows(self) -> list[LimitRow]:
        """Return all rows, the one with the most failures first."""
        async with self.sessions() as session:
            return list(await session.scalars(select(LimitRow).order_by(LimitRow.failures.desc(), LimitRow.key)))


async def bench_of(client: KwikClient) -> SqlBench:
    """Create the table and return a bench on the database of the client."""
    sessions = client.app.state.SessionLocal
    async with sessions.begin() as session:
        await (await session.connection()).run_sync(LimitBase.metadata.create_all)
    return SqlBench(client.app, sessions)


@pytest.fixture
async def bench(client: KwikClient) -> SqlBench:
    """Return a limiter in a transaction that the test rolls back."""
    return await bench_of(client)


@pytest.fixture
async def concurrent_bench(concurrent_client: KwikClient) -> SqlBench:
    """Return a limiter on a database of its own, with real commits, that the application uses."""
    bench = await bench_of(concurrent_client)
    concurrent_client.app.state.login_limiter = bench.login_limiter
    return bench


async def log_in(client: KwikClient, password: str = WRONG) -> httpx2.Response:
    """Try a password at kwik's login."""
    return await client.post(LOGIN, data={"username": EMAIL, "password": password})


class TestSqlLoginLimiter(LimiterRules):
    """The rule, counted in a table."""


class TestRow:
    """What the table has of an attempt."""

    async def test_it_does_not_say_who_it_was(self, bench: SqlBench) -> None:
        """The hashes need the secret key, so nobody finds the address by trying all of them."""
        await fail(bench, 1)
        (row,) = await bench.rows()
        assert len(row.key) == len(row.account) == HASH_LENGTH
        settings = bench.app.state.settings
        bench.app.state.settings = settings.model_copy(update={"SECRET_KEY": "another-key-of-the-same-application"})
        await fail(bench, 1)
        assert len({value for row in await bench.rows() for value in (row.key, row.account)}) == 2 + 2

    async def test_the_account_is_the_same_from_everywhere(self, bench: SqlBench) -> None:
        """So a later kwik can count or clear all addresses of one account and one purpose."""
        await fail(bench, 4)
        await fail(bench, 3, address=OTHER_ADDRESS)
        await fail(bench, 2, purpose="second-factor")
        await fail(bench, 1, username=OTHER_EMAIL)
        first, second, purpose, other = [row.account for row in await bench.rows()]
        assert first == second
        assert len({first, purpose, other}) == 3  # noqa: PLR2004 - as many as are named


class TestSharedCount:
    """What a table has over the memory of a worker."""

    async def test_two_workers_share_it(self, bench: SqlBench) -> None:
        """Each worker has a limiter of its own."""
        await fail(bench, FAILURES - 1)
        bench.use()
        assert await admitted(bench, 2) == [None, about(WAIT)]

    @pytest.mark.parametrize("failures", [FAILURES, 4 * FAILURES])
    @pytest.mark.parametrize("level", ["READ COMMITTED", "REPEATABLE READ", "SERIALIZABLE"])
    async def test_a_hundred_attempts_at_the_same_moment(
        self, concurrent_bench: SqlBench, level: str, failures: int, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        """As many are admitted as are free, whatever isolation the database has by default."""
        attempts = 100
        # On a busy machine they wait longer for the 30 connections than a request is to wait.
        monkeypatch.setattr(sql_limiter, "_CONNECTION_SECONDS", WAIT_LIMIT)
        engine = concurrent_bench.sessions.kw["bind"].execution_options(isolation_level=level)
        concurrent_bench.login_limiter = SqlLoginLimiter(
            LimitRow, failures=failures, session_factory=async_sessionmaker(engine)
        )
        answers = await asyncio.gather(*(admitted(concurrent_bench) for _ in range(attempts)))
        assert answers.count([None]) == failures
        assert answers.count([about(WAIT)]) == attempts - failures

    @pytest.mark.parametrize("path", [LOGIN, OWN_PASSWORD])
    async def test_it_lasts_although_the_request_is_refused(
        self, concurrent_client: KwikClient, concurrent_bench: SqlBench, regular_user: User, path: str
    ) -> None:
        """The count is committed before the password is checked, and the request is rolled back."""
        users = IdentityAwareTestClient(concurrent_client)
        for _ in range(FAILURES):
            refused = (
                await log_in(concurrent_client)
                if path == LOGIN
                else await users.put_as(regular_user, path, json=WRONG_CHANGE)
            )
            assert refused.status_code == HTTPStatus.UNAUTHORIZED
        assert [row.failures for row in await concurrent_bench.rows()] == [FAILURES]


class TestConnections:
    """The connections that the limiter needs besides that of the request."""

    async def test_a_login_holds_none_while_it_checks_the_password(
        self, concurrent_client: KwikClient, concurrent_bench: SqlBench, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        """As without a limiter."""
        pool = concurrent_bench.sessions.kw["bind"].pool
        in_use: list[int] = []
        check = security_core.verify_password

        def noted(plain_password: str, hashed_password: str) -> bool:
            in_use.append(pool.checkedout())
            return check(plain_password, hashed_password)

        monkeypatch.setattr(security_core, "verify_password", noted)
        assert (await log_in(concurrent_client)).status_code == HTTPStatus.UNAUTHORIZED
        assert in_use == [0]
        assert len(await concurrent_bench.rows()) == 1

    @pytest.mark.parametrize("has_its_own", [False, True])
    async def test_as_many_requests_as_the_pool_has_connections(
        self, concurrent_client: KwikClient, concurrent_bench: SqlBench, regular_user: User, *, has_its_own: bool
    ) -> None:
        """
        Each has a connection for its user, and none is left for the limiter.

        They give up after a second, so that everybody else goes on. With connections of its own the limiter counts all.
        """
        settings: BaseKwikSettings = concurrent_bench.app.state.settings
        requests = settings.POSTGRES_POOL_SIZE + settings.POSTGRES_MAX_OVERFLOW
        own = create_async_engine(settings, database=concurrent_bench.sessions.kw["bind"].url.database)
        together, all_wait = asyncio.Barrier(requests), asyncio.Event()

        class AllAtOnce(SqlLoginLimiter):
            """Waits until each request has its connection."""

            async def admit(self, attempt: LoginAttempt) -> float | None:
                await together.wait()
                all_wait.set()
                return await super().admit(attempt)

        concurrent_client.app.state.login_limiter = AllAtOnce(
            LimitRow, failures=NO_LIMIT, session_factory=create_async_session_factory(own) if has_its_own else None
        )
        users = IdentityAwareTestClient(concurrent_client)
        assert (await users.get_as(regular_user, ME)).status_code == HTTPStatus.OK

        async def somebody_else() -> int:
            await asyncio.wait_for(all_wait.wait(), WAIT_LIMIT)
            return (await users.get_as(regular_user, ME)).status_code

        began = time.monotonic()
        bystander = asyncio.ensure_future(somebody_else())
        responses = await asyncio.gather(
            *(users.put_as(regular_user, OWN_PASSWORD, json=WRONG_CHANGE) for _ in range(requests))
        )
        took = time.monotonic() - began
        await own.dispose()

        assert await bystander == HTTPStatus.OK
        statuses = {response.status_code for response in responses}
        if has_its_own:
            assert statuses == {HTTPStatus.UNAUTHORIZED}
            assert [row.failures for row in await concurrent_bench.rows()] == [requests]
        else:
            assert HTTPStatus.SERVICE_UNAVAILABLE in statuses
            assert statuses <= {HTTPStatus.SERVICE_UNAVAILABLE, HTTPStatus.UNAUTHORIZED}
            assert took < settings.POSTGRES_POOL_TIMEOUT / 2
            assert all(
                response.headers["Retry-After"]
                for response in responses
                if response.status_code == HTTPStatus.SERVICE_UNAVAILABLE
            )

    async def test_a_connection_that_takes_long_to_open(
        self, concurrent_bench: SqlBench, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        """The first login after a start waits for it, as every request does: cut off, no login would ever get one."""
        monkeypatch.setattr(sql_limiter, "_CONNECTION_SECONDS", 0.05)
        url = concurrent_bench.sessions.kw["bind"].url.set(drivername="postgresql")

        async def open_slowly() -> psycopg.AsyncConnection:
            await asyncio.sleep(0.2)
            return await psycopg.AsyncConnection.connect(url.render_as_string(hide_password=False))

        engine = sqlalchemy_create_async_engine("postgresql+psycopg://", async_creator=open_slowly)
        try:
            concurrent_bench.login_limiter = SqlLoginLimiter(LimitRow, session_factory=async_sessionmaker(engine))
            assert await admitted(concurrent_bench, 2) == [None, None]
        finally:
            await engine.dispose()

    async def test_an_attempt_needs_a_request(self) -> None:
        """The key and the database are those of its application."""
        with pytest.raises(TypeError, match="needs the request"):
            await SqlLoginLimiter(LimitRow).admit(LoginAttempt(username=EMAIL, address=ADDRESS))


class TestForgotten:
    """Rows that count no more are deleted, some at a time."""

    PORTION = 10
    MINUTE = 60

    @pytest.fixture(autouse=True)
    def _small_portions(self, monkeypatch: pytest.MonkeyPatch) -> None:
        """Delete ten rows at a time, by a clock that the test moves."""
        self.now = 1000.0
        monkeypatch.setattr(sql_limiter, "_PORTION", self.PORTION)
        monkeypatch.setattr(sql_limiter, "_now", lambda: self.now)

    async def add_rows(self, bench: SqlBench, number: int, *, age: float, blocked_for: float | None = None) -> None:
        """Add rows without an attempt for `age` seconds, which were in a wait or are for `blocked_for` seconds."""
        now = datetime.now(UTC)
        async with bench.sessions.begin() as session:
            before = await session.scalar(select(func.count()).select_from(LimitRow))
            session.add_all(
                LimitRow(
                    key=f"key {before + index}",
                    account="account",
                    failures=FAILURES if blocked_for is not None else 1,
                    blocked_until=None if blocked_for is None else now + timedelta(seconds=blocked_for),
                    updated_at=now - timedelta(seconds=age),
                )
                for index in range(number)
            )

    async def test_a_portion_at_each_attempt_until_none_is_left(self, bench: SqlBench) -> None:
        """Then none for a minute."""
        await self.add_rows(bench, 2 * self.PORTION + 5, age=DAY + 60)
        left = []
        for _ in range(4):
            await admitted(bench)
            left.append(len(await bench.rows()) - 1)
        assert left == [self.PORTION + 5, 5, 0, 0]

        await self.add_rows(bench, 1, age=DAY + 60)
        await admitted(bench, username=OTHER_EMAIL)
        assert len(await bench.rows()) == 1 + 1 + 1
        self.now += self.MINUTE
        await admitted(bench, username=OTHER_EMAIL)
        assert len(await bench.rows()) == 1 + 1

    @pytest.mark.parametrize(
        ("age", "blocked_for", "stays"),
        [
            (HOUR - 60, None, True),
            (HOUR + 60, None, False),
            (HOUR + 60, -HOUR, True),
            (DAY + 60, -HOUR, False),
            (DAY + 60, HOUR, True),
        ],
    )
    async def test_what_still_counts_stays(
        self, bench: SqlBench, age: float, blocked_for: float | None, *, stays: bool
    ) -> None:
        """A few failures for an hour, five for a day, and a wait until it ends."""
        await self.add_rows(bench, 1, age=age, blocked_for=blocked_for)
        await admitted(bench)
        assert ("key 0" in {row.key for row in await bench.rows()}) is stays


class TestWithTheTestingPlugin:
    """What a test of an application sees of the count."""

    async def test_the_count_of_the_login_lasts(self, client: KwikClient, bench: SqlBench) -> None:
        """The login has no transaction that a refusal could take back."""
        client.app.state.login_limiter = SqlLoginLimiter(LimitRow, failures=2)
        statuses = [(await log_in(client)).status_code for _ in range(3)]
        assert statuses == [HTTPStatus.UNAUTHORIZED] * 2 + [HTTPStatus.TOO_MANY_REQUESTS]
        assert len(await bench.rows()) == 1

    async def test_that_of_a_route_with_a_user_does_not(
        self, client: KwikClient, bench: SqlBench, regular_user: User
    ) -> None:
        """All sessions of the test share one connection, so the refusal of the request undoes the count too."""
        client.app.state.login_limiter = bench.login_limiter
        refused = await IdentityAwareTestClient(client).put_as(regular_user, OWN_PASSWORD, json=WRONG_CHANGE)
        assert refused.status_code == HTTPStatus.UNAUTHORIZED
        assert await bench.rows() == []


class NotMapped(LoginLimitColumns):
    """A class without a table."""


@pytest.mark.parametrize("model", [NotMapped, User, LoginLimitColumns, LimitRow.__table__, None])
def test_what_is_no_table_for_the_count(model: object) -> None:
    """It is refused at once, and not at the first login."""
    with pytest.raises(TypeError, match=r"^model must be a mapped class with the columns of LoginLimitColumns"):
        SqlLoginLimiter(model)  # type: ignore[arg-type]
