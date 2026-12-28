"""
What the routes of kwik tell the function that gets the sign-in events, one after the other.

The application of these tests has one database connection, and its function writes to the account that an event is
about: it would find no connection, or wait for a lock, if the request still held one of the two.
"""

from __future__ import annotations

import asyncio
import dataclasses
from datetime import UTC, datetime, timedelta
from http import HTTPStatus
from typing import TYPE_CHECKING, Annotated, Any, NamedTuple

import jwt
import pytest
from fastapi import APIRouter, Depends, Request
from fastapi.security import OAuth2PasswordRequestForm  # noqa: TC002 - FastAPI resolves annotations at runtime
from sqlalchemy import text, update

import kwik.api.endpoints.login as login_endpoints
from kwik.api.api import build_api_router
from kwik.api.endpoints import users as users_endpoints
from kwik.applications import Kwik
from kwik.auth import InMemoryAuthSessionStore, InMemoryLoginLimiter
from kwik.crud import crud_users
from kwik.dependencies import (  # noqa: TC001 - as above
    AuthSessions,
    NoUserContext,
    Settings,
    UserContext,
    current_token,
    current_user,
)
from kwik.exceptions import AccessDeniedError, AuthenticationFailedError
from kwik.models import User
from kwik.schemas import AdminPasswordReset, UserPasswordChange, UserProfileUpdate
from kwik.security import create_refresh_token, generate_password_reset_token
from tests.shared import marker_name

if TYPE_CHECKING:
    import httpx2
    from sqlalchemy.ext.asyncio import AsyncSession

    from kwik.auth import AuthSession, SignInEvent
    from kwik.settings import BaseKwikSettings
    from kwik.testing.client import KwikClient

API = "/api/v1"
LOGIN = f"{API}/login"
USERS = f"{API}/users"
SETTINGS = {"POSTGRES_POOL_SIZE": 1, "POSTGRES_MAX_OVERFLOW": 0, "POSTGRES_POOL_TIMEOUT": 1.0}
COOKIE = "myapp_refresh"
RIGHT = "the-right-password"
WRONG = "a-wrong-password"
NEW = "another-password"
TOO_LONG = "x" * 100
NO_GRACE_SECONDS = 0
A_MOMENT = timedelta(seconds=60)

own_router = APIRouter(prefix="/own")


class WrongInputError(Exception):
    """What an application answers in place of kwik's error."""


@own_router.put("/password")
async def change_password(  # noqa: PLR0913, PLR0917
    user: current_user,
    obj_in: UserPasswordChange,
    context: UserContext,
    token: current_token,
    store: AuthSessions,
    request: Request,
) -> str:
    """Change the password with kwik's function, and use the account after a refusal."""
    try:
        await users_endpoints.update_my_password(user, obj_in, context, token, store, request)
    except AuthenticationFailedError:
        return user.email
    return "changed"


@own_router.post("/login")
async def log_in_and_fail(
    form_data: Annotated[OAuth2PasswordRequestForm, Depends()],
    settings: Settings,
    context: NoUserContext,
    store: AuthSessions,
    request: Request,
) -> None:
    """Log in with kwik's function, and refuse the request after it."""
    await login_endpoints.login_access_token(form_data, settings, context, store, request)
    raise AccessDeniedError


@own_router.post("/logout")
async def sign_out(token: current_token, store: AuthSessions, settings: Settings, request: Request) -> dict:
    """Sign out with kwik's function, as a route could be written for 2.5."""
    return await login_endpoints.logout(token, store, None, settings, request)


@own_router.put("/quiet/{user_id}")
async def update_and_reset(  # noqa: PLR0913, PLR0917
    user_id: int,
    user_in: UserProfileUpdate,
    context: UserContext,
    settings: Settings,
    store: AuthSessions,
    token: current_token,
) -> None:
    """Reset a password and update the user, with kwik's functions as they were before they took the request."""
    reset = AdminPasswordReset(new_password=NEW)
    await users_endpoints.admin_reset_password(user_id, reset, context, settings, token, store)
    await users_endpoints.update_user(user_id, user_in, context, settings, store, token)
    await login_endpoints.logout(token, store)


@pytest.fixture(scope="session")
def kwik_app(settings: BaseKwikSettings) -> Kwik:
    """Return an application whose requests share one connection."""
    router = build_api_router()
    router.include_router(own_router)
    return Kwik(settings=settings.model_copy(update=SETTINGS), api_router=router)


class Person(NamedTuple):
    """Somebody with an account."""

    id: int
    email: str


class Office:
    """An application with its people, and what its function was told."""

    def __init__(self, client: KwikClient, settings: BaseKwikSettings) -> None:
        """Take the events of the application."""
        self.client = client
        self.state = client.app.state
        self.settings = settings
        self.store = InMemoryAuthSessionStore()
        self.state.auth_session_store = self.store
        self.state.on_sign_in_event = self.listen
        self.events: list[SignInEvent] = []
        self.secrets = {RIGHT, WRONG, NEW, TOO_LONG}

    async def listen(self, event: SignInEvent, session: AsyncSession) -> None:
        """Write to the account, as a function that counts failures does, and keep the event."""
        await session.execute(text("SET LOCAL lock_timeout = '500ms'"))
        await session.execute(update(User).where(User.id == event.user_id).values(name=User.name))
        self.events.append(event)

    def told(self) -> list[dict[str, Any]]:
        """Return what the events since the last call say, without what is empty, and look at the rest."""
        events, self.events = self.events, []
        result = []
        for event in events:
            fields = {field.name: getattr(event, field.name) for field in dataclasses.fields(event)}
            assert fields.pop("request").app is self.client.app
            assert datetime.now(UTC) - fields.pop("at") < A_MOMENT
            assert not [secret for secret in self.secrets if secret in repr(event) or secret in repr(fields)]
            fields["ended_session_ids"] = sorted(fields["ended_session_ids"])
            result.append({name: value for name, value in fields.items() if value not in (None, [], {})})
        return result

    async def log_in(self, email: str, password: str = RIGHT, *, url: str = f"{LOGIN}/access-token") -> httpx2.Response:
        """Log somebody in."""
        self.secrets.add(email)
        response = await self.client.post(url, data={"username": email, "password": password})
        if response.is_success:
            self.secrets.update(token for name, token in response.json().items() if token and name.endswith("_token"))
        return response

    async def pair_of(self, email: str, password: str = RIGHT) -> dict[str, str]:
        """Log somebody in, and forget the event."""
        response = await self.log_in(email, password)
        assert response.status_code == HTTPStatus.OK
        self.events.clear()
        return response.json()

    async def act_as(self, pair: dict[str, str], person: Person) -> dict[str, str]:
        """Impersonate somebody, and forget the event."""
        response = await self.client.post(f"{LOGIN}/impersonate", params={"user_id": person.id}, headers=bearer(pair))
        assert response.status_code == HTTPStatus.OK
        self.events.clear()
        return response.json()

    async def add(self, admin: dict[str, str], *permissions: str) -> Person:
        """Give somebody an account, with a role that has the permissions."""
        email = f"{marker_name().split(':')[1]}@example.com"
        account = {"name": "Ada", "surname": "Lovelace", "email": email, "password": RIGHT, "is_active": True}
        headers = bearer(admin)
        person = (await self.client.post(f"{USERS}/", json=account, headers=headers)).json()
        if permissions:
            role = await self.client.post(f"{API}/roles/", json={"name": email, "is_active": True}, headers=headers)
            for permission in permissions:
                found = await self.client.get(f"{API}/permissions/?filter_key=name&value={permission}", headers=headers)
                await self.client.post(
                    f"{API}/roles/{role.json()['id']}/permissions",
                    json={"permission_id": found.json()["data"][0]["id"]},
                    headers=headers,
                )
            given = await self.client.post(
                f"{API}/roles/{role.json()['id']}/users", json={"user_id": person["id"]}, headers=headers
            )
            assert given.is_success
        return Person(person["id"], email)

    async def deactivate(self, person: Person) -> None:
        """Set an account inactive behind the back of kwik, whose sessions go on."""
        async with self.state.SessionLocal.begin() as session:
            await session.execute(update(User).where(User.id == person.id).values(is_active=False))

    def use(self, **settings: object) -> None:
        """Change settings of the application."""
        self.settings = self.settings.model_copy(update=settings)
        self.state.settings = self.settings


def bearer(pair: dict[str, str]) -> dict[str, str]:
    """Return the header with the access token of a pair."""
    return {"Authorization": f"Bearer {pair['access_token']}"}


def sid_of(pair: dict[str, str], token: str = "access_token") -> str:
    """Return the id of the session of a pair."""
    return jwt.decode(pair[token], options={"verify_signature": False})["sid"]


@pytest.fixture
def office(concurrent_client: KwikClient) -> Office:
    """Return the application on a database of its own, whose commits are real."""
    return Office(concurrent_client, concurrent_client.app.state.settings)


@pytest.fixture
async def admin_pair(office: Office) -> dict[str, str]:
    """Return the tokens of the first administrator."""
    return await office.pair_of(office.settings.FIRST_SUPERUSER, office.settings.FIRST_SUPERUSER_PASSWORD)


@pytest.fixture
async def admin(office: Office, admin_user: User) -> Person:
    """Return the first administrator."""
    return Person(admin_user.id, office.settings.FIRST_SUPERUSER)


@pytest.fixture
async def ada(office: Office, admin_pair: dict[str, str]) -> Person:
    """Return somebody without permissions."""
    return await office.add(admin_pair)


class SlowStore(InMemoryAuthSessionStore):
    """A store with which requests at the same moment have all read a session before one of them ends it."""

    async def get(self, session_id: str) -> AuthSession | None:
        """Read, and wait."""
        record = await super().get(session_id)
        await asyncio.sleep(0.05)
        return record


class SilentStore(InMemoryAuthSessionStore):
    """A store that does not say what it has ended."""

    async def revoke(self, session_id: str, *, at: datetime) -> None:
        """Revoke."""
        await super().revoke(session_id, at=at)

    async def revoke_user(self, user_id: int, *, at: datetime, except_session_id: str | None = None) -> None:
        """Revoke."""
        await super().revoke_user(user_id, at=at, except_session_id=except_session_id)


class TestLogin:
    """`POST /login/access-token`."""

    async def test_a_login(self, office: Office, ada: Person) -> None:
        """The event has the session that was opened."""
        pair = (await office.log_in(ada.email)).json()
        assert office.told() == [{"name": "signed_in", "user_id": ada.id, "session_id": sid_of(pair)}]

    async def test_a_login_without_sessions(self, office: Office, ada: Person) -> None:
        """There is none to name."""
        office.state.auth_session_store = None
        await office.log_in(ada.email)
        assert office.told() == [{"name": "signed_in", "user_id": ada.id}]

    async def test_a_refusal(self, office: Office, ada: Person) -> None:
        """The reason tells the application what the answer does not tell the client."""
        unknown = await office.log_in("nobody@example.com")
        wrong = await office.log_in(ada.email, WRONG)
        await office.deactivate(ada)
        inactive = await office.log_in(ada.email)

        assert unknown.json() == wrong.json() == inactive.json()
        assert office.told() == [
            {"name": "sign_in_refused", "reason": "unknown"},
            {"name": "sign_in_refused", "user_id": ada.id, "reason": "password"},
            {"name": "sign_in_refused", "user_id": ada.id, "reason": "inactive"},
        ]

    async def test_an_account_that_changes_all_the_time(
        self, office: Office, ada: Person, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        """Kwik checks the password twice, and that is one refusal."""

        async def changed(user: User, **_: object) -> None:
            raise login_endpoints._AccountChangedError(reason="changed", user_id=user.id)

        monkeypatch.setattr(login_endpoints, "_open_session_after_check", changed)
        assert (await office.log_in(ada.email)).status_code == HTTPStatus.UNAUTHORIZED
        assert office.told() == [{"name": "sign_in_refused", "user_id": ada.id, "reason": "changed"}]

    async def test_what_the_limiter_does_not_count(self, office: Office, ada: Person) -> None:
        """Neither who has to wait, nor a password that cannot be right: both cost nothing, so anybody could go on."""
        office.state.login_limiter = InMemoryLoginLimiter(failures=1)
        statuses = [(await office.log_in(ada.email, password)).status_code for password in (TOO_LONG, WRONG, RIGHT)]
        assert statuses == [HTTPStatus.UNAUTHORIZED, HTTPStatus.UNAUTHORIZED, HTTPStatus.TOO_MANY_REQUESTS]
        assert office.told() == [{"name": "sign_in_refused", "user_id": ada.id, "reason": "password"}]

    async def test_a_check_of_the_application(
        self, office: Office, ada: Person, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        """One that says nothing about its refusal, and that may take any password."""

        async def authenticate(**_: object) -> User:
            raise AuthenticationFailedError

        monkeypatch.setattr(crud_users, "authenticate", authenticate)
        for password in (RIGHT, TOO_LONG):
            await office.log_in(ada.email, password)
        assert office.told() == [{"name": "sign_in_refused"}] * 2

    async def test_a_login_that_comes_to_nothing(
        self, office: Office, ada: Person, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        """Whatever fails after it, nobody has signed in."""
        refused = await office.log_in(ada.email, url=f"{API}/own/login")
        assert refused.status_code == HTTPStatus.FORBIDDEN

        async def fail(_: object) -> None:
            raise AccessDeniedError

        monkeypatch.setattr(type(office.state.SessionLocal()), "commit", fail)
        assert (await office.log_in(ada.email)).status_code == HTTPStatus.FORBIDDEN
        monkeypatch.undo()
        assert office.told() == []


class TestRefresh:
    """`POST /login/refresh`."""

    async def refresh(self, office: Office, token: str) -> httpx2.Response:
        """Refresh."""
        return await office.client.post(f"{LOGIN}/refresh", json={"refresh_token": token})

    async def test_a_token_that_was_used(self, office: Office, ada: Person) -> None:
        """It ends the session, once."""
        office.use(REFRESH_REUSE_GRACE_SECONDS=NO_GRACE_SECONDS)
        pair = await office.pair_of(ada.email)
        used = pair["refresh_token"]
        statuses = [(await self.refresh(office, used)).status_code for _ in range(3)]
        assert statuses == [HTTPStatus.OK, HTTPStatus.UNAUTHORIZED, HTTPStatus.UNAUTHORIZED]
        sid = sid_of(pair)
        assert office.told() == [
            {"name": "token_reused", "user_id": ada.id, "session_id": sid, "ended_session_ids": [sid]}
        ]

    async def test_an_account_that_is_inactive(self, office: Office, ada: Person) -> None:
        """It ends the session too."""
        pair = await office.pair_of(ada.email)
        await office.deactivate(ada)
        assert (await self.refresh(office, pair["refresh_token"])).status_code == HTTPStatus.UNAUTHORIZED
        sid = sid_of(pair)
        assert office.told() == [
            {"name": "session_stopped", "user_id": ada.id, "session_id": sid, "ended_session_ids": [sid]}
        ]

    async def test_an_impersonation_that_may_not_go_on(
        self, office: Office, admin: Person, admin_pair: dict[str, str], ada: Person
    ) -> None:
        """The event has both of its people."""
        child = await office.act_as(admin_pair, ada)
        await office.deactivate(admin)
        await self.refresh(office, child["refresh_token"])
        sid = sid_of(child)
        assert office.told() == [
            {
                "name": "session_stopped",
                "user_id": ada.id,
                "by_user_id": admin.id,
                "session_id": sid,
                "ended_session_ids": [sid],
            }
        ]

    async def test_what_ends_nothing(self, office: Office, ada: Person) -> None:
        """A refresh that works, and one with a token that is broken or has expired."""
        pair = await office.pair_of(ada.email)
        past = datetime.now(UTC) - A_MOMENT
        expired = create_refresh_token(
            user_id=ada.id, session_id=sid_of(pair), token_id="any", expires_at=past, settings=office.settings
        )
        statuses = [(await self.refresh(office, token)).status_code for token in (pair["refresh_token"], "x", expired)]
        assert statuses == [HTTPStatus.OK, HTTPStatus.UNAUTHORIZED, HTTPStatus.UNAUTHORIZED]
        assert office.told() == []


class TestLogout:
    """`POST /login/logout`."""

    async def test_each_way(self, office: Office, ada: Person) -> None:
        """One event for each session that a token names, whichever token it is."""
        first, second, third = [await office.pair_of(ada.email) for _ in range(3)]
        await office.client.post(f"{LOGIN}/logout", headers=bearer(first))
        body = {"refresh_token": second["refresh_token"]}
        await office.client.post(f"{LOGIN}/logout", json=body, headers=bearer(second))
        # The session of the access token has ended by now, and that of the other goes on.
        body = {"refresh_token": third["refresh_token"]}
        for _ in range(2):
            assert (await office.client.post(f"{LOGIN}/logout", json=body, headers=bearer(second))).is_success
        assert office.told() == [
            {
                "name": "signed_out",
                "user_id": ada.id,
                "session_id": sid_of(pair),
                "ended_session_ids": [sid_of(pair)],
            }
            for pair in (first, second, third)
        ]

    async def test_two_sessions(self, office: Office, admin: Person, admin_pair: dict[str, str], ada: Person) -> None:
        """One request can end two."""
        pair = await office.pair_of(ada.email)
        body = {"refresh_token": pair["refresh_token"]}
        assert (await office.client.post(f"{LOGIN}/logout", json=body, headers=bearer(admin_pair))).is_success
        assert [(event["user_id"], event["session_id"]) for event in office.told()] == [
            (admin.id, sid_of(admin_pair)),
            (ada.id, sid_of(pair)),
        ]

    async def test_an_impersonation(
        self, office: Office, admin: Person, admin_pair: dict[str, str], ada: Person
    ) -> None:
        """Without the cookie the session of the impersonator goes on."""
        child = await office.act_as(admin_pair, ada)
        await office.client.post(f"{LOGIN}/logout", headers=bearer(child))
        assert office.told() == [
            {
                "name": "signed_out",
                "user_id": ada.id,
                "by_user_id": admin.id,
                "session_id": sid_of(child),
                "ended_session_ids": [sid_of(child)],
            }
        ]

    async def test_an_impersonation_with_the_cookie(
        self, office: Office, admin: Person, admin_pair: dict[str, str], ada: Person
    ) -> None:
        """Both sessions end, and it is one logout, although the access token and the cookie name the session."""
        office.use(REFRESH_TOKEN_COOKIE=COOKIE)
        child = await office.act_as(admin_pair, ada)
        assert (await office.client.post(f"{LOGIN}/logout", headers=bearer(child))).is_success
        assert office.told() == [
            {
                "name": "signed_out",
                "user_id": ada.id,
                "by_user_id": admin.id,
                "session_id": sid_of(child),
                "ended_session_ids": sorted([sid_of(admin_pair), sid_of(child)]),
            }
        ]

    @pytest.mark.parametrize("kind", [InMemoryAuthSessionStore, SilentStore])
    async def test_a_session_that_has_expired(
        self, office: Office, ada: Person, kind: type[InMemoryAuthSessionStore]
    ) -> None:
        """Its refresh token still names it, and it had ended before the logout, whatever the store says."""
        office.state.auth_session_store = store = kind()
        pair = await office.pair_of(ada.email)
        record = await store.get(sid_of(pair))
        await store.update(dataclasses.replace(record, expires_at=datetime.now(UTC)))
        body = {"refresh_token": pair["refresh_token"]}
        assert (await office.client.post(f"{LOGIN}/logout", json=body)).is_success
        assert (await store.get(sid_of(pair))).revoked_at is not None
        assert office.told() == []

    async def test_a_commit_that_fails(self, office: Office, ada: Person, monkeypatch: pytest.MonkeyPatch) -> None:
        """The store may have written nothing then."""
        pair = await office.pair_of(ada.email)

        async def fail(_: object) -> None:
            raise AccessDeniedError

        monkeypatch.setattr(type(office.state.SessionLocal()), "commit", fail)
        response = await office.client.post(f"{LOGIN}/logout", headers=bearer(pair))
        monkeypatch.undo()
        assert response.status_code == HTTPStatus.FORBIDDEN
        assert office.told() == []

    @pytest.mark.parametrize("with_access_token", [False, True])
    async def test_at_the_same_moment(self, office: Office, ada: Person, *, with_access_token: bool) -> None:
        """Requests that have all seen the session go on end it once."""
        office.state.auth_session_store = SlowStore()
        pair = await office.pair_of(ada.email)
        sent = {"headers": bearer(pair)} if with_access_token else {"json": {"refresh_token": pair["refresh_token"]}}
        logouts = (office.client.post(f"{LOGIN}/logout", **sent) for _ in range(5))
        assert all(response.is_success for response in await asyncio.gather(*logouts))
        assert [event["name"] for event in office.told()] == ["signed_out"]

    async def test_a_store_that_does_not_say(self, office: Office, ada: Person) -> None:
        """The event is there, without the ids of what has ended, and not for a session that had ended before."""
        office.state.auth_session_store = SilentStore()
        first, second = [await office.pair_of(ada.email) for _ in range(2)]
        await office.client.post(f"{LOGIN}/logout", headers=bearer(first))
        for _ in range(2):
            await office.client.post(f"{LOGIN}/logout", json={"refresh_token": second["refresh_token"]})
        assert office.told() == [
            {"name": "signed_out", "user_id": ada.id, "session_id": sid_of(pair)} for pair in (first, second)
        ]


class TestImpersonation:
    """`POST /login/impersonate` and `POST /login/stop_impersonating`."""

    @pytest.mark.parametrize("cookie", [None, COOKIE])
    async def test_there_and_back(
        self, office: Office, admin: Person, admin_pair: dict[str, str], ada: Person, cookie: str | None
    ) -> None:
        """Both events name the session of the impersonation, so they belong together."""
        office.use(REFRESH_TOKEN_COOKIE=cookie)
        began = await office.client.post(f"{LOGIN}/impersonate", params={"user_id": ada.id}, headers=bearer(admin_pair))
        child = began.json()
        ended = await office.client.post(f"{LOGIN}/stop_impersonating", headers=bearer(child))
        assert ended.is_success

        people = {"user_id": ada.id, "by_user_id": admin.id, "session_id": sid_of(child)}
        # With the cookie nobody has the refresh token of the impersonator's own session any more.
        gone = [sid_of(child)] if cookie is None else sorted([sid_of(admin_pair), sid_of(child)])
        assert office.told() == [
            {"name": "impersonation_began", **people},
            {"name": "impersonation_ended", **people, "ended_session_ids": gone},
        ]

    async def test_without_sessions(self, office: Office, admin: Person, ada: Person) -> None:
        """The two people are known all the same."""
        office.state.auth_session_store = None
        pair = await office.pair_of(admin.email, office.settings.FIRST_SUPERUSER_PASSWORD)
        began = await office.client.post(f"{LOGIN}/impersonate", params={"user_id": ada.id}, headers=bearer(pair))
        await office.client.post(f"{LOGIN}/stop_impersonating", headers=bearer(began.json()))
        people = {"user_id": ada.id, "by_user_id": admin.id}
        assert office.told() == [
            {"name": "impersonation_began", **people},
            {"name": "impersonation_ended", **people},
        ]

    async def test_back_at_the_same_moment(self, office: Office, admin: Person, ada: Person) -> None:
        """Each request gets a session of its own, and the impersonation has ended once."""
        office.state.auth_session_store = SlowStore()
        pair = await office.pair_of(admin.email, office.settings.FIRST_SUPERUSER_PASSWORD)
        child = await office.act_as(pair, ada)
        stops = (office.client.post(f"{LOGIN}/stop_impersonating", headers=bearer(child)) for _ in range(3))
        assert all(response.is_success for response in await asyncio.gather(*stops))
        assert [event["ended_session_ids"] for event in office.told()] == [[sid_of(child)]]

    async def test_back_to_a_session_that_is_too_old(self, office: Office, admin: Person, ada: Person) -> None:
        """A store that ends the new session at once, by a limit of its own: no tokens that work for nothing."""

        class LimitedStore(InMemoryAuthSessionStore):
            async def create(self, session: AuthSession) -> None:
                if limits:
                    session.expires_at = session.created_at
                await super().create(session)

        limits: list[bool] = []
        office.state.auth_session_store = LimitedStore()
        pair = await office.pair_of(admin.email, office.settings.FIRST_SUPERUSER_PASSWORD)
        child = await office.act_as(pair, ada)
        limits.append(True)

        response = await office.client.post(f"{LOGIN}/stop_impersonating", headers=bearer(child))

        assert response.status_code == HTTPStatus.UNAUTHORIZED
        assert office.told() == []


CHANGE = {"old_password": RIGHT, "new_password": NEW}
RESET = {"new_password": NEW}


class TestPasswords:
    """The four routes that write a password, and the change of the email, which asks for it."""

    async def test_with_a_link(self, office: Office, ada: Person) -> None:
        """Nobody is signed in then."""
        pair = await office.pair_of(ada.email)
        async with office.state.SessionLocal() as session:
            hashed = (await session.get_one(User, ada.id)).hashed_password
        token = generate_password_reset_token(email=ada.email, settings=office.settings, password_hash=hashed)
        response = await office.client.post(f"{LOGIN}/reset-password", json={"token": token, "password": NEW})
        assert response.is_success
        assert office.told() == [
            {"name": "password_changed", "user_id": ada.id, "reason": "link", "ended_session_ids": [sid_of(pair)]}
        ]

    async def test_ones_own(self, office: Office, ada: Person) -> None:
        """The session of the request goes on."""
        here, elsewhere = [await office.pair_of(ada.email) for _ in range(2)]
        assert (await office.client.put(f"{USERS}/me/password", json=CHANGE, headers=bearer(here))).is_success
        assert office.told() == [
            {
                "name": "password_changed",
                "user_id": ada.id,
                "session_id": sid_of(here),
                "reason": "own",
                "ended_session_ids": [sid_of(elsewhere)],
            }
        ]

    @pytest.mark.parametrize(("path", "body"), [("password", CHANGE), ("reset-password", RESET)])
    async def test_by_an_administrator(  # noqa: PLR0913, PLR0917
        self, office: Office, admin: Person, admin_pair: dict[str, str], ada: Person, path: str, body: dict[str, str]
    ) -> None:
        """The session is that of the administrator."""
        pair = await office.pair_of(ada.email)
        response = await office.client.put(f"{USERS}/{ada.id}/{path}", json=body, headers=bearer(admin_pair))
        assert response.is_success
        assert office.told() == [
            {
                "name": "password_changed",
                "user_id": ada.id,
                "by_user_id": admin.id,
                "session_id": sid_of(admin_pair),
                "reason": "administrator",
                "ended_session_ids": [sid_of(pair)],
            }
        ]

    async def test_by_somebody_who_impersonates(
        self, office: Office, admin: Person, admin_pair: dict[str, str], ada: Person
    ) -> None:
        """It is the person who did it, and the session tells which account they used."""
        grace = await office.add(admin_pair, "password_reset", "user_update")
        child = await office.act_as(admin_pair, grace)
        for target in (grace, ada):
            response = await office.client.put(f"{USERS}/{target.id}/reset-password", json=RESET, headers=bearer(child))
            assert response.is_success
        assert office.told() == [
            {
                "name": "password_changed",
                "user_id": target.id,
                "by_user_id": admin.id,
                "session_id": sid_of(child),
                "reason": reason,
            }
            for target, reason in ((grace, "own"), (ada, "administrator"))
        ]

    @pytest.mark.parametrize(
        ("path", "body"),
        [
            ("me/password", {**CHANGE, "old_password": WRONG}),
            ("me", {"email": "new@example.com", "current_password": WRONG}),
        ],
    )
    async def test_a_wrong_one(self, office: Office, ada: Person, path: str, body: dict[str, str]) -> None:
        """Somebody may have found a device that is signed in."""
        pair = await office.pair_of(ada.email)
        for password in (WRONG, TOO_LONG):
            sent = {name: password if value == WRONG else value for name, value in body.items()}
            response = await office.client.put(f"{USERS}/{path}", json=sent, headers=bearer(pair))
            assert response.status_code in {HTTPStatus.UNAUTHORIZED, HTTPStatus.FORBIDDEN}
        assert office.told() == [
            {"name": "password_refused", "user_id": ada.id, "session_id": sid_of(pair), "reason": "password"}
        ]

    @pytest.mark.parametrize("limited", [False, True])
    async def test_a_wrong_one_of_somebody_else(
        self,
        office: Office,
        admin: Person,
        admin_pair: dict[str, str],
        ada: Person,
        *,
        limited: bool,
    ) -> None:
        """Whether there is a limiter or not, and for an account that is inactive too. Nobody has none."""
        office.state.login_limiter = InMemoryLoginLimiter() if limited else None
        url = f"{USERS}/{{}}/password"
        body = {**CHANGE, "old_password": WRONG}
        await office.client.put(url.format(ada.id), json=body, headers=bearer(admin_pair))
        await office.deactivate(ada)
        await office.client.put(url.format(ada.id), json=CHANGE, headers=bearer(admin_pair))
        nobody = await office.client.put(url.format(2_000_000), json=body, headers=bearer(admin_pair))
        assert nobody.status_code == HTTPStatus.NOT_FOUND
        who = {"user_id": ada.id, "by_user_id": admin.id, "session_id": sid_of(admin_pair)}
        assert office.told() == [
            {"name": "password_refused", **who, "reason": "password"},
            {"name": "password_refused", **who, "reason": "inactive"},
        ]

    @pytest.mark.parametrize(
        ("path", "body"), [("me/password", CHANGE), ("me", {"email": "new@example.com", "current_password": RIGHT})]
    )
    async def test_one_that_was_changed_meanwhile(
        self, office: Office, ada: Person, path: str, body: dict[str, str], monkeypatch: pytest.MonkeyPatch
    ) -> None:
        """Kwik has locked the account when it finds that out, and the function can write to it all the same."""
        pair = await office.pair_of(ada.email)

        def after(check: Any) -> Any:  # noqa: ANN401
            async def checked(*given: object, **named: object) -> object:
                result = await check(*given, **named)
                async with office.state.SessionLocal.begin() as other:
                    await other.execute(update(User).where(User.id == ada.id).values(hashed_password="another"))
                return result

            return checked

        # The request holds the one connection while it checks, so somebody else gets another one.
        engine = office.state.SessionLocal.kw["bind"]
        monkeypatch.setattr(engine.sync_engine.pool, "_max_overflow", 1)
        monkeypatch.setattr(crud_users, "authenticate", after(crud_users.authenticate))
        monkeypatch.setattr(users_endpoints, "check_password", after(users_endpoints.check_password))
        response = await office.client.put(f"{USERS}/{path}", json=body, headers=bearer(pair))
        assert response.status_code in {HTTPStatus.UNAUTHORIZED, HTTPStatus.FORBIDDEN}
        assert office.told() == [
            {"name": "password_refused", "user_id": ada.id, "session_id": sid_of(pair), "reason": "changed"}
        ]

    async def test_no_password_at_all(self, office: Office, ada: Person) -> None:
        """Nobody has guessed anything."""
        pair = await office.pair_of(ada.email)
        response = await office.client.put(f"{USERS}/me", json={"email": "new@example.com"}, headers=bearer(pair))
        assert response.status_code == HTTPStatus.FORBIDDEN
        assert office.told() == []

    async def test_a_route_around_it(self, office: Office, ada: Person) -> None:
        """A route that uses the account after the refusal finds it as it was, and the event is sent."""
        pair = await office.pair_of(ada.email)
        body = {**CHANGE, "old_password": WRONG}
        response = await office.client.put(f"{API}/own/password", json=body, headers=bearer(pair))
        assert response.json() == ada.email
        assert [event["name"] for event in office.told()] == ["password_refused"]


class TestDeactivation:
    """`PUT /users/{id}` with an `is_active` that is false."""

    async def test_once(self, office: Office, admin: Person, admin_pair: dict[str, str], ada: Person) -> None:
        """An account that is inactive already, or another change, gives no event."""
        pair = await office.pair_of(ada.email)
        for change in ({"name": "Grace"}, {"is_active": False}, {"is_active": False}, {"is_active": True}):
            assert (await office.client.put(f"{USERS}/{ada.id}", json=change, headers=bearer(admin_pair))).is_success
        assert office.told() == [
            {
                "name": "account_deactivated",
                "user_id": ada.id,
                "by_user_id": admin.id,
                "session_id": sid_of(admin_pair),
                "ended_session_ids": [sid_of(pair)],
            }
        ]


class TestRoutesOfAnApplication:
    """Those that call the functions of kwik as they could before."""

    async def test_a_logout_without_the_session(self, office: Office, ada: Person) -> None:
        """It has its event all the same."""
        pair = await office.pair_of(ada.email)
        assert (await office.client.post(f"{API}/own/logout", headers=bearer(pair))).is_success
        sid = sid_of(pair)
        assert office.told() == [
            {"name": "signed_out", "user_id": ada.id, "session_id": sid, "ended_session_ids": [sid]}
        ]

    async def test_without_the_request(self, office: Office, admin_pair: dict[str, str], ada: Person) -> None:
        """They work, and there is no event."""
        pair = await office.pair_of(ada.email)
        response = await office.client.put(
            f"{API}/own/quiet/{ada.id}", json={"is_active": False}, headers=bearer(admin_pair)
        )
        assert response.is_success
        for ended in (pair, admin_pair):
            me = await office.client.get(f"{USERS}/me", headers=bearer(ended))
            assert me.status_code == HTTPStatus.UNAUTHORIZED
        assert office.told() == []
