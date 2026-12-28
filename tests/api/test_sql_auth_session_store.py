"""The auth session store with a table: the contract that it shares with the one in memory, and what is its own."""

from __future__ import annotations

import asyncio
from datetime import UTC, datetime, timedelta
from http import HTTPStatus
from typing import TYPE_CHECKING, Any

import pytest
from sqlalchemy import ForeignKey, String, delete, func, select, text, update
from sqlalchemy.exc import DBAPIError
from sqlalchemy.ext.asyncio import async_sessionmaker
from sqlalchemy.orm import DeclarativeBase, Mapped, mapped_column

from kwik.auth import AuthSession, AuthSessionColumns, SqlAuthSessionStore, issue_session, open_session
from kwik.models import Base, User
from kwik.security import decode_token
from tests.store_rules import EXPIRES, LATER, NOW, People, StoreRules, record_of

if TYPE_CHECKING:
    from collections.abc import Callable

    import httpx2
    from sqlalchemy import Table
    from sqlalchemy.ext.asyncio import AsyncSession

    from kwik.database import KwikAsyncSession
    from kwik.settings import BaseKwikSettings
    from kwik.testing.client import KwikClient
    from kwik.testing.fixtures.factories import UserFactory

LOGIN = "/api/v1/login"
ME = "/api/v1/users/me"
ADDRESS = "192.0.2.1"
ONE_SECOND = timedelta(seconds=1)
ONE_DAY = timedelta(days=1)
LIFETIME = timedelta(days=90)
CASCADES = {("user_id", "users.id", "CASCADE"), ("impersonator_user_id", "users.id", "CASCADE")}


class UserSession(AuthSessionColumns, Base):
    """The sessions, as the handbook declares them."""

    __tablename__ = "kwik_test_user_sessions"

    address: Mapped[str | None] = mapped_column(String(45))
    terms: Mapped[int] = mapped_column(default=1)
    remember: Mapped[bool] = mapped_column(default=True)


class OtherBase(DeclarativeBase):
    """A declarative base of an application, which knows nothing of the tables of kwik."""


class OtherSession(AuthSessionColumns, OtherBase):
    """The sessions on another base."""

    __tablename__ = "kwik_test_other_sessions"


class PlainSession(AuthSessionColumns, OtherBase):
    """The sessions of an application that wants no foreign key, or another one."""

    __tablename__ = "kwik_test_plain_sessions"

    user_id: Mapped[int] = mapped_column(ForeignKey(User.__table__.c.id, ondelete="RESTRICT"))
    impersonator_user_id: Mapped[int | None] = mapped_column()


@pytest.fixture
async def people(user_factory: UserFactory, admin_user: User) -> People:
    """Return three accounts, in the transaction of the test."""
    user, other = [await user_factory(email=f"{name}@example.com") for name in ("user", "other")]
    return People(user=user.id, admin=admin_user.id, other=other.id)


@pytest.fixture
async def other_tables(session: KwikAsyncSession) -> None:
    """Make the tables on the other base, in the transaction of the test."""
    await (await session.connection()).run_sync(OtherBase.metadata.create_all)


@pytest.fixture
def store(session: KwikAsyncSession) -> SqlAuthSessionStore[UserSession]:
    """Return a store on the transaction of the test."""
    return SqlAuthSessionStore(session, UserSession)


class TestTheStore(StoreRules):
    """The contract, in a table."""


@pytest.mark.usefixtures("other_tables")
class TestOnAnotherBase(StoreRules):
    """The contract, in a table on a declarative base with a `MetaData` of its own."""

    @pytest.fixture
    def store(self, session: KwikAsyncSession) -> SqlAuthSessionStore[OtherSession]:
        """Return a store on the transaction of the test."""
        return SqlAuthSessionStore(session, OtherSession)


def foreign_keys(table: Table) -> set[tuple[str, str, str | None]]:
    """Return what the foreign keys of a table say."""
    return {(key.parent.name, key.target_fullname, key.ondelete) for key in table.foreign_keys}


class TestColumns:
    """The columns that a model gets."""

    def test_the_foreign_keys(self) -> None:
        """They are there on each base, and a model can declare a column again."""
        assert foreign_keys(UserSession.__table__) == foreign_keys(OtherSession.__table__) == CASCADES
        assert foreign_keys(PlainSession.__table__) == {("user_id", "users.id", "RESTRICT")}

    def test_the_indexes(self) -> None:
        """What a revocation looks for, and what the deletion of a user does, has one."""
        indexed = {column.name for index in UserSession.__table__.indexes for column in index.columns}
        assert indexed == {"user_id", "impersonator_user_id", "parent_session_id"}

    @pytest.mark.usefixtures("other_tables")
    @pytest.mark.parametrize("model", [UserSession, OtherSession])
    @pytest.mark.parametrize("deleted", ["user", "admin"])
    async def test_whoever_deletes_a_user_ends_the_sessions(
        self, session: KwikAsyncSession, people: People, model: type[AuthSessionColumns], deleted: str
    ) -> None:
        """Their own, and those in which they are impersonated or impersonate somebody."""
        store = SqlAuthSessionStore(session, model)
        await store.create(record_of(people.other, "own"))
        child = {"impersonator_user_id": people.other, "parent_session_id": "own"}
        await store.create(record_of(people.user, "child", **child))
        await store.create(record_of(people.admin, "unrelated"))
        gone = people.other if deleted == "admin" else people.user

        await session.execute(delete(User).where(User.id == gone))

        left = list(await session.scalars(select(model.id).order_by(model.id)))
        assert left == (["unrelated"] if deleted == "admin" else ["own", "unrelated"])

    async def test_the_record_of_a_row(
        self, store: SqlAuthSessionStore[UserSession], session: KwikAsyncSession, people: People
    ) -> None:
        """Its times are in UTC, whatever the time zone of the database session is."""
        await store.create(record_of(people.user))
        session.expunge_all()
        await session.execute(text("SET LOCAL TIME ZONE 'Europe/Rome'"))

        record = (await session.scalars(select(UserSession))).one().as_auth_session()

        assert record == record_of(people.user)
        assert (record.created_at.tzinfo, record.expires_at.tzinfo) == (UTC, UTC)


class TestWhatIsItsOwn:
    """What the table has over the contract."""

    async def test_columns_of_the_application(self, session: KwikAsyncSession, people: People) -> None:
        """They are written with the session, and stay."""
        store = SqlAuthSessionStore(session, UserSession, columns={"address": ADDRESS, "terms": 2})
        await store.create(record_of(people.user))
        await store.rotate("s-1", expected_token_id="jti-1", new_token_id="jti-2", expires_at=EXPIRES, rotated_at=LATER)
        await store.update(record_of(people.user, expires_at=LATER))
        await store.revoke("s-1", at=LATER)

        rows = (await session.execute(select(UserSession.address, UserSession.terms, UserSession.expires_at))).all()

        assert rows == [(ADDRESS, 2, LATER)]

    async def test_an_update_of_no_session(
        self, store: SqlAuthSessionStore[UserSession], session: KwikAsyncSession, people: People
    ) -> None:
        """It makes none."""
        await store.update(record_of(people.user))
        assert await session.scalar(select(func.count()).select_from(UserSession)) == 0

    async def test_a_session_that_was_revoked_does_not_rotate(
        self, store: SqlAuthSessionStore[UserSession], people: People
    ) -> None:
        """So a refresh that comes at the same moment as the revocation gets nothing."""
        await store.create(record_of(people.user, revoked_at=LATER))
        rotated = await store.rotate(
            "s-1", expected_token_id="jti-1", new_token_id="jti-2", expires_at=EXPIRES, rotated_at=LATER
        )
        assert rotated is None

    async def test_a_row_that_the_database_session_holds(
        self, store: SqlAuthSessionStore[UserSession], session: KwikAsyncSession, people: People
    ) -> None:
        """It says what the table has after each method, and keeps what the application has changed on it."""
        await store.create(record_of(people.user))
        row = await session.get_one(UserSession, "s-1")
        # As another request does, which the row does not see.
        elsewhere = update(UserSession).values(refresh_token_id="jti-9").execution_options(synchronize_session=False)
        await session.execute(elsewhere)
        row.address = ADDRESS

        record = await store.get("s-1")

        assert record is not None
        assert (record.refresh_token_id, row.refresh_token_id, row.address) == ("jti-9", "jti-9", ADDRESS)
        await store.rotate(
            "s-1", expected_token_id="jti-9", new_token_id="jti-10", expires_at=EXPIRES, rotated_at=LATER
        )
        assert (row.refresh_token_id, row.rotated_at) == ("jti-10", LATER)
        await store.update(record_of(people.user, expires_at=LATER))
        assert (row.refresh_token_id, row.expires_at) == ("jti-1", LATER)
        await store.revoke_user(people.user, at=LATER)
        assert row.revoked_at == LATER
        await session.flush()
        assert await session.scalar(select(UserSession.address)) == ADDRESS

    async def test_each_method_is_one_statement(
        self, store: SqlAuthSessionStore[UserSession], people: People, count_statements: Callable[[], int]
    ) -> None:
        """`get` runs in every request, and the others are right because they are one."""
        rotation = {"new_token_id": "jti-2", "expires_at": EXPIRES, "rotated_at": LATER}
        calls: list[Callable[[], Any]] = [
            lambda: store.create(record_of(people.user)),
            lambda: store.get("s-1"),
            lambda: store.get("s-1"),
            lambda: store.update(record_of(people.user)),
            lambda: store.rotate("s-1", expected_token_id="jti-1", **rotation),
            lambda: store.revoke("s-1", at=LATER),
            lambda: store.revoke_user(people.user, at=LATER),
            lambda: store.delete_ended(older_than=ONE_DAY),
        ]
        for call in calls:
            before = count_statements()
            await call()
            assert count_statements() - before == 1

    async def test_a_derived_class(self, session: KwikAsyncSession, people: People) -> None:
        """Rules of the application about its own columns, as the handbook has them."""

        class Store(SqlAuthSessionStore[UserSession]):
            async def get(self, session_id: str) -> AuthSession | None:
                row = await self.session.get(self.model, session_id, populate_existing=True)
                return None if row is None or row.terms < 1 else row.as_auth_session()

            async def rotate(self, session_id: str, *, expires_at: datetime, **values: Any) -> AuthSession | None:  # noqa: ANN401
                row = await self.session.get(self.model, session_id)
                if row is not None and not row.remember:
                    expires_at = row.expires_at
                return await super().rotate(session_id, expires_at=expires_at, **values)

        for session_id, columns in (("old terms", {"terms": 0}), ("short", {"remember": False}), ("long", {})):
            await Store(session, UserSession, columns=columns).create(record_of(people.user, session_id))
        store = Store(session, UserSession)

        assert await store.get("old terms") is None
        assert await store.get("short") == record_of(people.user, "short")
        rotation = {"expected_token_id": "jti-1", "new_token_id": "jti-2", "rotated_at": LATER}
        for session_id, end in (("short", EXPIRES), ("long", EXPIRES + ONE_DAY)):
            rotated = await store.rotate(session_id, expires_at=EXPIRES + ONE_DAY, **rotation)
            assert rotated is not None
            assert rotated.expires_at == end


class TestLifetime:
    """A session that ends some time after its login, however often it is refreshed."""

    async def test_a_new_session(self, session: KwikAsyncSession, people: People, settings: BaseKwikSettings) -> None:
        """The refresh token has the end of the session, in whole seconds."""
        now = datetime.now(UTC)
        store = SqlAuthSessionStore(session, UserSession, lifetime=ONE_DAY)

        issued = await issue_session(user_id=people.user, settings=settings, store=store, now=now)

        end = (now + ONE_DAY).replace(microsecond=0)
        assert issued.record.expires_at == end
        assert await store.get(issued.record.id) == issued.record
        payload = decode_token(token=issued.token.refresh_token, settings=settings, token_type="refresh")
        assert payload.exp == end.timestamp()

    async def test_one_that_ends_before(self, session: KwikAsyncSession, people: People) -> None:
        """A longer lifetime changes nothing."""
        store = SqlAuthSessionStore(session, UserSession, lifetime=LIFETIME)
        record = record_of(people.user)
        await store.create(record)
        assert record.expires_at == EXPIRES

    async def test_a_refresh(self, session: KwikAsyncSession, people: People) -> None:
        """The end moves with each refresh, up to the lifetime after the login."""
        store = SqlAuthSessionStore(session, UserSession, lifetime=LIFETIME)
        await store.create(record_of(people.user, created_at=NOW + timedelta(milliseconds=700)))
        ends = []
        for number, days in enumerate((60, 120), start=1):
            rotated = await store.rotate(
                "s-1",
                expected_token_id=f"jti-{number}",
                new_token_id=f"jti-{number + 1}",
                expires_at=NOW + timedelta(days=days),
                rotated_at=LATER,
            )
            assert rotated is not None
            ends.append(rotated.expires_at)
        assert ends == [NOW + timedelta(days=60), NOW + LIFETIME]

    async def test_a_session_that_goes_on_from_another(
        self, session: KwikAsyncSession, people: People, settings: BaseKwikSettings
    ) -> None:
        """As after an impersonation: it is as old as the first one."""
        now = datetime.now(UTC)
        store = SqlAuthSessionStore(session, UserSession, lifetime=LIFETIME)
        login = now - LIFETIME + ONE_DAY
        first = await issue_session(user_id=people.user, settings=settings, store=store, now=login)
        rotation = {"expected_token_id": first.record.refresh_token_id, "new_token_id": "jti-2"}
        parent = await store.rotate(first.record.id, **rotation, expires_at=now + LIFETIME, rotated_at=now)

        second = await issue_session(user_id=people.user, settings=settings, store=store, continues=parent, now=now)

        assert second.record.expires_at == (login + LIFETIME).replace(microsecond=0)

    @pytest.mark.parametrize("lifetime", [timedelta(0), -ONE_DAY])
    def test_none_that_ends_at_once(self, session: KwikAsyncSession, lifetime: timedelta) -> None:
        """Nobody could sign in."""
        with pytest.raises(ValueError, match=r"^lifetime must be above zero, and "):
            SqlAuthSessionStore(session, UserSession, lifetime=lifetime)


class TestDeleteEnded:
    """The rows that nobody needs any more."""

    async def test_what_goes(self, store: SqlAuthSessionStore[UserSession], people: People) -> None:
        """What was revoked or has expired longer ago than that. A session that goes on stays, however old it is."""
        now = datetime.now(UTC)
        month, week = timedelta(days=30), timedelta(days=7)
        ends = {
            "goes on": {"expires_at": now + ONE_DAY, "created_at": now - LIFETIME},
            "revoked lately": {"expires_at": now + ONE_DAY, "revoked_at": now - ONE_DAY},
            "expired lately": {"expires_at": now - ONE_DAY},
            "revoked long ago": {"expires_at": now + ONE_DAY, "revoked_at": now - month},
            "expired long ago": {"expires_at": now - month},
        }
        for session_id, fields in ends.items():
            await store.create(record_of(people.user, session_id, **fields))

        assert await store.delete_ended(older_than=week) == len(["revoked long ago", "expired long ago"])

        assert [session_id for session_id in ends if await store.get(session_id) is not None] == list(ends)[:3]
        assert await store.delete_ended(older_than=timedelta(0)) == len(["revoked lately", "expired lately"])
        assert await store.get("goes on") is not None

    async def test_not_the_future(self, store: SqlAuthSessionStore[UserSession]) -> None:
        """It would delete sessions that go on."""
        with pytest.raises(ValueError, match=r"^older_than must not be below zero, and "):
            await store.delete_ended(older_than=-ONE_SECOND)


class TestWhatItRefuses:
    """What would fail only at the first login."""

    @pytest.mark.parametrize("model", [User, AuthSessionColumns, UserSession.__table__, None])
    def test_a_model_without_the_columns(self, session: KwikAsyncSession, model: Any) -> None:  # noqa: ANN401
        """The error says what is missing."""
        with pytest.raises(TypeError, match=r"^model must be a mapped class with the columns of AuthSessionColumns"):
            SqlAuthSessionStore(session, model)

    def test_a_column_of_kwik(self, session: KwikAsyncSession) -> None:
        """The application gives only its own."""
        with pytest.raises(TypeError, match=r"^kwik sets these columns itself: revoked_at, user_id$"):
            SqlAuthSessionStore(session, UserSession, columns={"user_id": 1, "revoked_at": None, "address": ADDRESS})


@pytest.fixture
def signed_in(concurrent_client: KwikClient, regular_user: User) -> Callable[..., Any]:
    """Return a function that gives the application a store and signs somebody in, on a database of its own."""

    async def sign_in(**arguments: object) -> dict[str, str]:
        state = concurrent_client.app.state
        # The application of the suite has one in memory, which would be asked first.
        state.auth_session_store = None
        state.auth_session_store_factory = lambda _request, session, _settings: SqlAuthSessionStore(
            session, UserSession, **arguments
        )  # type: ignore[arg-type]
        form = {"username": regular_user.email, "password": "regularpassword123"}
        response = await concurrent_client.post(f"{LOGIN}/access-token", data=form)
        assert response.status_code == HTTPStatus.OK
        async with state.SessionLocal() as session:
            assert await session.scalar(select(func.count()).select_from(UserSession)) == 1
        return response.json()

    return sign_in


class TestInAnApplication:
    """The store of each request, with real commits."""

    @staticmethod
    async def refresh(client: KwikClient, token: str) -> httpx2.Response:
        """Refresh."""
        return await client.post(f"{LOGIN}/refresh", json={"refresh_token": token})

    async def test_two_refreshes_at_the_same_moment(
        self, concurrent_client: KwikClient, signed_in: Callable[..., Any]
    ) -> None:
        """One of them installs the next token, and all get that one."""
        pair = await signed_in()
        answers = await asyncio.gather(*(self.refresh(concurrent_client, pair["refresh_token"]) for _ in range(8)))
        assert {answer.status_code for answer in answers} == {HTTPStatus.OK}
        assert len({answer.json()["refresh_token"] for answer in answers}) == 1

    async def test_a_token_that_was_used_ends_the_session(
        self, concurrent_client: KwikClient, signed_in: Callable[..., Any], monkeypatch: pytest.MonkeyPatch
    ) -> None:
        """The refused request keeps the revocation, although it is on its database session."""
        pair = await signed_in()
        later = (await self.refresh(concurrent_client, pair["refresh_token"])).json()
        monkeypatch.setattr(concurrent_client.app.state.settings, "REFRESH_REUSE_GRACE_SECONDS", 0)
        assert (await self.refresh(concurrent_client, pair["refresh_token"])).status_code == HTTPStatus.UNAUTHORIZED
        me = await concurrent_client.get(ME, headers={"Authorization": f"Bearer {later['access_token']}"})
        assert me.status_code == HTTPStatus.UNAUTHORIZED

    async def test_a_lifetime_for_sessions_that_are_older(
        self, concurrent_client: KwikClient, signed_in: Callable[..., Any]
    ) -> None:
        """Turned on later, it ends them at the next refresh, which is no reuse."""
        pair = await signed_in(lifetime=LIFETIME)
        sessions = concurrent_client.app.state.SessionLocal
        async with sessions.begin() as session:
            await session.execute(update(UserSession).values(created_at=UserSession.created_at - LIFETIME - ONE_DAY))

        response = await self.refresh(concurrent_client, pair["refresh_token"])

        assert response.status_code == HTTPStatus.UNAUTHORIZED
        assert response.json()["detail"] == "Invalid or expired token"
        async with sessions() as session:
            row = (await session.scalars(select(UserSession))).one()
        assert (row.revoked_at, row.rotated_at) == (None, None)

    async def test_a_lost_race_at_repeatable_read(
        self, concurrent_client: KwikClient, regular_user: User, settings: BaseKwikSettings
    ) -> None:
        """The second one gets an error of the database, and no token of its own."""
        factory = concurrent_client.app.state.SessionLocal
        engine = factory.kw["bind"].execution_options(isolation_level="REPEATABLE READ")
        sessions: async_sessionmaker[AsyncSession] = async_sessionmaker(engine)
        async with sessions.begin() as session:
            store = SqlAuthSessionStore(session, UserSession)
            token = await open_session(user_id=regular_user.id, settings=settings, store=store)
        payload = decode_token(token=token.refresh_token, settings=settings, token_type="refresh")
        now = datetime.now(UTC)
        rotation = {"expected_token_id": payload.jti, "expires_at": now + ONE_DAY, "rotated_at": now}

        async with sessions() as first, sessions() as second:
            stores = [SqlAuthSessionStore(session, UserSession) for session in (first, second)]
            for each in stores:
                assert await each.get(payload.sid) is not None
            assert await stores[0].rotate(payload.sid, new_token_id="first", **rotation) is not None
            await first.commit()
            with pytest.raises(DBAPIError, match="could not serialize access"):
                await stores[1].rotate(payload.sid, new_token_id="second", **rotation)

        async with sessions() as session:
            assert await session.scalar(select(UserSession.refresh_token_id)) == "first"
