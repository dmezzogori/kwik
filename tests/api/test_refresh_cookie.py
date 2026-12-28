"""
The refresh token in a cookie, with ``REFRESH_TOKEN_COOKIE``: the routes of kwik, and those of an application.

The clients keep cookies, as a browser does. The routes under ``/own`` call the endpoint functions of kwik as an
application did before there was a cookie.
"""

from __future__ import annotations

import asyncio
from dataclasses import replace
from datetime import UTC, datetime, timedelta
from http import HTTPStatus
from typing import TYPE_CHECKING, Annotated, Any

import jwt
import psycopg
import pytest
from fastapi import APIRouter, Depends, FastAPI, Request, Response
from fastapi.security import OAuth2PasswordRequestForm  # noqa: TC002 - FastAPI resolves annotations at runtime
from pydantic import AnyHttpUrl
from sqlalchemy.exc import OperationalError

from kwik.api.api import build_api_router
from kwik.api.endpoints.login import impersonate, login_access_token, logout, refresh, stop_impersonating
from kwik.applications import Kwik
from kwik.auth import InMemoryAuthSessionStore, delete_refresh_cookie, open_session, send_refresh_cookie
from kwik.database import _NOT_CONNECTED
from kwik.dependencies import (  # noqa: TC001 - as above
    AuthSessions,
    NoUserContext,
    Settings,
    UserContext,
    current_token,
    current_user,
)
from kwik.dependencies.token import _get_auth_session_store
from kwik.exceptions import OtherOriginError
from kwik.schemas import RefreshRequest, Token
from kwik.security import create_refresh_token, decode_token
from kwik.testing.client import KwikClient
from tests.support import running

if TYPE_CHECKING:
    import httpx2

    from kwik.auth import AuthSession
    from kwik.models import User
    from kwik.settings import BaseKwikSettings

COOKIE = "myapp_refresh"
API = "/api/v1"
LOGIN = f"{API}/login"
LOGIN_URL = f"{LOGIN}/access-token"
REFRESH_URL = f"{LOGIN}/refresh"
LOGOUT_URL = f"{LOGIN}/logout"
IMPERSONATE_URL = f"{LOGIN}/impersonate"
STOP_URL = f"{LOGIN}/stop_impersonating"
ME_URL = f"{API}/users/me"
ORIGIN = "https://app.example.com"
CROSS_SITE = {"Sec-Fetch-Site": "cross-site"}
INVALID_TOKEN = 'Bearer error="invalid_token"'
NO_GRACE_SECONDS = 0
LONG_AGO = timedelta(days=80)
SOON = timedelta(hours=1)

own_router = APIRouter(prefix="/own")


@own_router.post("/access-token", response_model=Token)
async def own_login(
    form_data: Annotated[OAuth2PasswordRequestForm, Depends()],
    settings: Settings,
    context: NoUserContext,
    store: AuthSessions,
    request: Request,
) -> Token:
    """Log in."""
    return await login_access_token(form_data, settings, context, store, request)


@own_router.post("/refresh", response_model=Token)
async def own_refresh(body: RefreshRequest, settings: Settings, store: AuthSessions, context: NoUserContext) -> Token:
    """Refresh."""
    return await refresh(body, settings, store, context)


@own_router.post("/impersonate", response_model=Token)
async def own_impersonate(  # noqa: PLR0913, PLR0917
    user_id: int,
    user: current_user,
    token: current_token,
    settings: Settings,
    context: UserContext,
    store: AuthSessions,
) -> Token:
    """Impersonate."""
    return await impersonate(user_id, user, token, settings, context, store)


@own_router.post("/stop_impersonating", response_model=Token)
async def own_stop(token: current_token, settings: Settings, context: NoUserContext, store: AuthSessions) -> Token:
    """Stop impersonating."""
    return await stop_impersonating(token, settings, context, store)


@own_router.post("/logout")
async def own_logout(token: current_token, store: AuthSessions) -> dict:
    """Sign out."""
    return await logout(token, store)


@own_router.post("/required")
async def with_a_body(body: RefreshRequest) -> None:
    """Need the body that the refresh of 2.4 needed."""


@own_router.post("/forget")
async def forget(request: Request, response: Response, settings: Settings) -> None:
    """Delete the cookie."""
    delete_refresh_cookie(request, response, settings=settings)


def application(settings: BaseKwikSettings, store: InMemoryAuthSessionStore | None) -> Kwik:
    """Return an application with the routes of kwik and those of this module."""
    router = build_api_router()
    router.include_router(own_router)
    return Kwik(settings=settings, api_router=router, auth_session_store=store)


@pytest.fixture(scope="session")
def cookie_settings(settings: BaseKwikSettings) -> BaseKwikSettings:
    """Return the settings with a cookie."""
    return settings.model_copy(update={"REFRESH_TOKEN_COOKIE": COOKIE})


@pytest.fixture(scope="session")
def kwik_app(cookie_settings: BaseKwikSettings, auth_store: InMemoryAuthSessionStore) -> Kwik:
    """Send the requests of the tests to an application with a cookie."""
    return application(cookie_settings, auth_store)


def bearer(token: str) -> dict[str, str]:
    """Return the header with an access token."""
    return {"Authorization": f"Bearer {token}"}


async def log_in(client: KwikClient, settings: BaseKwikSettings, url: str = LOGIN_URL) -> dict:
    """Log the first administrator in, and return the body."""
    form = {"username": settings.FIRST_SUPERUSER, "password": settings.FIRST_SUPERUSER_PASSWORD}
    response = await client.post(url, data=form)
    assert response.status_code == HTTPStatus.OK
    return response.json()


async def act_as(client: KwikClient, pair: dict, user: User, url: str = IMPERSONATE_URL) -> dict:
    """Impersonate `user` with the access token of `pair`, and return the body."""
    response = await client.post(url, params={"user_id": user.id}, headers=bearer(pair["access_token"]))
    assert response.status_code == HTTPStatus.OK
    return response.json()


def set_cookies(response: httpx2.Response) -> list[str]:
    """Return the ``Set-Cookie`` headers of a response."""
    return response.headers.get_list("set-cookie")


def assert_deletes(response: httpx2.Response) -> None:
    """Assert that a response deletes the cookie, with the path that it has."""
    (header,) = set_cookies(response)
    assert header.startswith(f"{COOKIE}=")
    assert {"Max-Age=0", f"Path={LOGIN}", "Secure", "HttpOnly", "SameSite=strict"} <= set(header.split("; "))


async def session_of(token: str, settings: BaseKwikSettings, store: InMemoryAuthSessionStore) -> AuthSession:
    """Return the record of the session of an access or a refresh token."""
    typ = "refresh" if decode_payload(token)["typ"] == "refresh" else "access"
    record = await store.get(decode_token(token=token, settings=settings, token_type=typ).sid)
    assert record is not None
    return record


def decode_payload(token: str) -> dict:
    """Return the claims of a token without a look at its signature."""
    return jwt.decode(token, options={"verify_signature": False})


class TestWithoutTheSetting:
    """Nothing is as it was not before."""

    @pytest.mark.usefixtures("admin_user")
    async def test_no_route_sets_a_cookie(self, settings: BaseKwikSettings, regular_user: User) -> None:
        """The refresh token is in the body of each answer."""
        app = application(settings, InMemoryAuthSessionStore()).app
        async with running(app), KwikClient(app) as client:
            pair = await log_in(client, settings)
            child = await act_as(client, pair, regular_user)
            stopped = await client.post(STOP_URL, headers=bearer(child["access_token"]) | CROSS_SITE)
            refreshed = await client.post(REFRESH_URL, json={"refresh_token": pair["refresh_token"]})
            forgotten = await client.post(f"{API}/own/forget")
            assert not client.cookies
        assert all(body["refresh_token"] for body in (pair, child, stopped.json(), refreshed.json()))
        assert set_cookies(forgotten) == []

    @pytest.mark.parametrize("body", [None, "{}"])
    async def test_a_refresh_without_a_token(self, settings: BaseKwikSettings, body: str | None) -> None:
        """It is refused as by any route whose body is missing."""
        app = application(settings, InMemoryAuthSessionStore()).app
        headers = {"Content-Type": "application/json"}
        async with running(app), KwikClient(app) as client:
            refused = await client.post(REFRESH_URL, content=body, headers=headers)
            usual = await client.post(f"{API}/own/required", content=body, headers=headers)
        assert refused.status_code == HTTPStatus.UNPROCESSABLE_ENTITY
        assert refused.json() == usual.json()


class TestCookie:
    """The token goes from one cookie to the next, and through no body."""

    async def test_login_and_refresh(
        self,
        client: KwikClient,
        cookie_settings: BaseKwikSettings,
        auth_store: InMemoryAuthSessionStore,
        loguru_messages: list[str],
    ) -> None:
        """A client that sends no body stays signed in, and never sees the token."""
        body, seen = await log_in(client, cookie_settings), [client.cookies[COOKIE]]
        assert body["refresh_token"] is None
        sid = (await session_of(seen[0], cookie_settings, auth_store)).id
        for _ in range(3):
            response = await client.post(REFRESH_URL)
            assert response.status_code == HTTPStatus.OK
            assert response.json()["refresh_token"] is None
            (header,) = set_cookies(response)
            seen.append(client.cookies[COOKIE])
            assert header.startswith(f"{COOKIE}={seen[-1]}; ")
            assert (await client.get(ME_URL, headers=bearer(response.json()["access_token"]))).is_success
        assert len(set(seen)) == len(seen)
        assert (await session_of(seen[-1], cookie_settings, auth_store)).id == sid
        log = "\n".join(loguru_messages)
        assert not [token for token in seen if token in log]

    async def test_the_attributes(
        self, client: KwikClient, cookie_settings: BaseKwikSettings, auth_store: InMemoryAuthSessionStore
    ) -> None:
        """It lasts as long as the session, and goes to the routes of the login only."""
        form = {"username": cookie_settings.FIRST_SUPERUSER, "password": cookie_settings.FIRST_SUPERUSER_PASSWORD}
        before = datetime.now(UTC)
        response = await client.post(LOGIN_URL, data=form)
        after = datetime.now(UTC)
        (header,) = set_cookies(response)
        attributes = dict(part.partition("=")[::2] for part in header.split("; ")[1:])
        age = int(attributes.pop("Max-Age"))
        assert attributes == {"Path": LOGIN, "SameSite": "strict", "HttpOnly": "", "Secure": ""}
        record = await session_of(client.cookies[COOKIE], cookie_settings, auth_store)
        # The cookie counts whole seconds.
        shortest, longest = ((record.expires_at - moment).total_seconds() for moment in (after, before))
        assert shortest - 1 <= age <= longest

        sent = [(await client.post(url)).request.headers.get("cookie") for url in (REFRESH_URL, ME_URL)]
        assert sent[0] is not None
        assert sent[1] is None

    async def test_a_token_in_the_body(
        self,
        client: KwikClient,
        cookie_settings: BaseKwikSettings,
        regular_user: User,
        auth_store: InMemoryAuthSessionStore,
    ) -> None:
        """Whoever has signed in before there was a cookie gets one, and the cookie counts once there are both."""
        old = await open_session(user_id=regular_user.id, settings=cookie_settings, store=auth_store)
        response = await client.post(REFRESH_URL, json={"refresh_token": old.refresh_token})
        assert response.json()["refresh_token"] is None
        assert response.status_code == HTTPStatus.OK

        await log_in(client, cookie_settings)
        response = await client.post(REFRESH_URL, json={"refresh_token": old.refresh_token})
        assert decode_payload(response.json()["access_token"])["sub"] != str(regular_user.id)

    async def test_two_refreshes_at_once(
        self,
        concurrent_client: KwikClient,
        cookie_settings: BaseKwikSettings,
        auth_store: InMemoryAuthSessionStore,
    ) -> None:
        """Two tabs get the same new cookie."""
        await log_in(concurrent_client, cookie_settings)
        responses = await asyncio.gather(*(concurrent_client.post(REFRESH_URL) for _ in range(2)))
        assert [response.status_code for response in responses] == [HTTPStatus.OK] * 2
        assert len({response.cookies[COOKIE] for response in responses}) == 1
        record = await session_of(concurrent_client.cookies[COOKIE], cookie_settings, auth_store)
        assert record.is_active(now=datetime.now(UTC))

    @pytest.mark.usefixtures("admin_user")
    async def test_a_mounted_application(self, cookie_settings: BaseKwikSettings) -> None:
        """The path of the cookie begins with that of the mount."""
        inner = application(cookie_settings, InMemoryAuthSessionStore()).app
        outer = FastAPI()
        outer.mount("/inner", inner)
        async with running(inner), KwikClient(outer) as client:
            await log_in(client, cookie_settings, f"/inner{LOGIN_URL}")
            assert (await client.post(f"/inner{REFRESH_URL}")).status_code == HTTPStatus.OK


class TestRefusal:
    """A refresh that is refused takes the cookie away, unless the token may be good."""

    async def test_a_cookie_that_works_no_more(
        self,
        client: KwikClient,
        cookie_settings: BaseKwikSettings,
        auth_store: InMemoryAuthSessionStore,
        monkeypatch: pytest.MonkeyPatch,
    ) -> None:
        """Broken, expired or used before: the answer is that of a token in the body, and deletes the cookie."""
        await log_in(client, cookie_settings)
        used = client.cookies[COOKIE]
        record = await session_of(used, cookie_settings, auth_store)
        assert (await client.post(REFRESH_URL)).is_success
        monkeypatch.setattr(cookie_settings, "REFRESH_REUSE_GRACE_SECONDS", NO_GRACE_SECONDS)
        past = datetime.now(UTC) - SOON
        expired = create_refresh_token(
            user_id=record.user_id, session_id=record.id, token_id="any", expires_at=past, settings=cookie_settings
        )
        for value in ("broken", expired, used):
            client.cookies.clear()
            response = await client.post(REFRESH_URL, headers={"Cookie": f"{COOKIE}={value}"})
            assert response.status_code == HTTPStatus.UNAUTHORIZED
            assert response.headers["WWW-Authenticate"] == INVALID_TOKEN
            assert_deletes(response)
        # The last one was a reuse.
        assert (await session_of(used, cookie_settings, auth_store)).revoked_at is not None

    async def test_a_session_that_is_too_old_for_its_store(
        self,
        cookie_settings: BaseKwikSettings,
        kwik_app: Kwik,
        client: KwikClient,
        monkeypatch: pytest.MonkeyPatch,
    ) -> None:
        """A store that ends the session in `rotate`, by a limit of its own: no new tokens, and no cookie any more."""

        class LimitedStore(InMemoryAuthSessionStore):
            async def rotate(self, session_id: str, *, rotated_at: datetime, **values: Any) -> AuthSession | None:  # noqa: ANN401
                return await super().rotate(session_id, rotated_at=rotated_at, **values | {"expires_at": rotated_at})

        store = LimitedStore()
        monkeypatch.setattr(kwik_app.app.state, "auth_session_store", store)
        await log_in(client, cookie_settings)
        cookie = client.cookies[COOKIE]

        response = await client.post(REFRESH_URL)

        assert response.status_code == HTTPStatus.UNAUTHORIZED
        assert response.json()["detail"] == "Invalid or expired token"
        assert_deletes(response)
        assert (await session_of(cookie, cookie_settings, store)).revoked_at is None

    @pytest.mark.parametrize("cookies", [None, f"{COOKIE}=one; {COOKIE}=two"])
    async def test_no_cookie_that_counts(self, client: KwikClient, cookies: str | None) -> None:
        """Nobody is signed in then, and no cookie is deleted: with two of them nobody knows whose it would be."""
        headers = {"Cookie": cookies} if cookies else {}
        for body, challenge in ((None, "Bearer"), ({"refresh_token": "broken"}, INVALID_TOKEN)):
            response = await client.post(REFRESH_URL, headers=headers, json=body)
            assert response.status_code == HTTPStatus.UNAUTHORIZED
            assert response.headers["WWW-Authenticate"] == challenge
            assert set_cookies(response) == []

    async def test_a_database_that_is_away(
        self,
        client: KwikClient,
        cookie_settings: BaseKwikSettings,
        auth_store: InMemoryAuthSessionStore,
        monkeypatch: pytest.MonkeyPatch,
    ) -> None:
        """The cookie stays, so whoever tries again later is still signed in."""
        no_connection = OperationalError("SELECT", {}, psycopg.OperationalError("connection refused"))
        setattr(no_connection, _NOT_CONNECTED, True)

        async def fail(_id: str) -> None:
            raise no_connection

        await log_in(client, cookie_settings)
        with monkeypatch.context() as patch:
            patch.setattr(auth_store, "get", fail)
            response = await client.post(REFRESH_URL)
        assert response.status_code == HTTPStatus.SERVICE_UNAVAILABLE
        assert set_cookies(response) == []
        assert (await client.post(REFRESH_URL)).status_code == HTTPStatus.OK


class TestImpersonation:
    """The browser has one cookie, so the impersonation takes the place of the own session, and back."""

    async def test_there_and_back(
        self,
        client: KwikClient,
        cookie_settings: BaseKwikSettings,
        regular_user: User,
        auth_store: InMemoryAuthSessionStore,
    ) -> None:
        """The way back ends both sessions, and opens a third, which is as old as the first and ends no later."""
        pair = await log_in(client, cookie_settings)
        parent = await session_of(client.cookies[COOKIE], cookie_settings, auth_store)
        aged = replace(parent, created_at=parent.created_at - LONG_AGO, expires_at=parent.created_at + SOON)
        await auth_store.update(aged)

        child = await act_as(client, pair, regular_user)
        assert child["refresh_token"] is None
        refreshed = (await client.post(REFRESH_URL)).json()
        assert decode_payload(refreshed["access_token"])["sub"] == str(regular_user.id)
        child_record = await session_of(client.cookies[COOKIE], cookie_settings, auth_store)

        stopped = await client.post(STOP_URL, headers=bearer(refreshed["access_token"]))
        assert stopped.json()["refresh_token"] is None
        record = await session_of(client.cookies[COOKIE], cookie_settings, auth_store)
        assert record.id not in {aged.id, child_record.id}
        assert (record.created_at, record.expires_at) == (aged.created_at, aged.expires_at.replace(microsecond=0))
        assert record.is_active(now=datetime.now(UTC))
        for ended in (aged.id, child_record.id):
            assert (await auth_store.get(ended)).revoked_at is not None
        assert (await client.post(REFRESH_URL)).status_code == HTTPStatus.OK


class TestLogout:
    """It ends what the browser has, deletes the cookie, and always succeeds."""

    @pytest.mark.parametrize("also_named_by", [None, "access token", "body"])
    async def test_the_session_of_the_cookie(
        self,
        client: KwikClient,
        cookie_settings: BaseKwikSettings,
        auth_store: InMemoryAuthSessionStore,
        also_named_by: str | None,
    ) -> None:
        """With an access token or without, as when that has expired. What names another session ends that one too."""
        other = await log_in(client, cookie_settings)
        body = {"refresh_token": client.cookies[COOKIE]} if also_named_by == "body" else None
        await log_in(client, cookie_settings)
        kept = client.cookies[COOKIE]
        headers = bearer(other["access_token"]) if also_named_by == "access token" else {}
        response = await client.post(LOGOUT_URL, headers=headers, json=body)
        assert (response.status_code, response.json()) == (HTTPStatus.OK, {"msg": "Session revoked"})
        assert_deletes(response)
        assert not client.cookies
        assert (await session_of(kept, cookie_settings, auth_store)).revoked_at is not None
        ended = await session_of(other["access_token"], cookie_settings, auth_store)
        assert (ended.revoked_at is None) is (also_named_by is None)

    async def test_without_anything_that_works(
        self, client: KwikClient, cookie_settings: BaseKwikSettings, auth_store: InMemoryAuthSessionStore
    ) -> None:
        """No cookie, a broken one or two of them: whoever wants to sign out is signed out."""
        body = await log_in(client, cookie_settings)
        kept = client.cookies[COOKIE]
        client.cookies.clear()
        for cookies in ({}, {"Cookie": f"{COOKIE}=broken"}, {"Cookie": f"{COOKIE}={kept}; {COOKIE}=planted"}):
            response = await client.post(LOGOUT_URL, headers=cookies | bearer("expired"))
            assert response.status_code == HTTPStatus.OK
            assert_deletes(response)
        assert (await session_of(body["access_token"], cookie_settings, auth_store)).revoked_at is None

    async def test_a_cookie_that_has_expired(
        self, client: KwikClient, cookie_settings: BaseKwikSettings, auth_store: InMemoryAuthSessionStore
    ) -> None:
        """It still names its session, which a store may let live longer."""
        body = await log_in(client, cookie_settings)
        record = await session_of(body["access_token"], cookie_settings, auth_store)
        expired = create_refresh_token(
            user_id=record.user_id,
            session_id=record.id,
            token_id="any",
            expires_at=datetime.now(UTC) - SOON,
            settings=cookie_settings,
        )
        client.cookies.clear()
        response = await client.post(LOGOUT_URL, headers={"Cookie": f"{COOKIE}={expired}"})
        assert_deletes(response)
        assert (await session_of(body["access_token"], cookie_settings, auth_store)).revoked_at is not None

    @pytest.mark.parametrize("named_by", ["cookie", "access token"])
    async def test_from_an_impersonation(
        self,
        client: KwikClient,
        cookie_settings: BaseKwikSettings,
        regular_user: User,
        auth_store: InMemoryAuthSessionStore,
        named_by: str,
    ) -> None:
        """The session of the administrator ends too: its refresh token has left the browser."""
        own = await log_in(client, cookie_settings)
        child = await act_as(client, own, regular_user)
        headers = {}
        if named_by == "access token":
            client.cookies.clear()
            headers = bearer(child["access_token"])
        assert (await client.post(LOGOUT_URL, headers=headers)).status_code == HTTPStatus.OK
        for token in (own["access_token"], child["access_token"]):
            assert (await session_of(token, cookie_settings, auth_store)).revoked_at is not None

    async def test_after_an_impersonation_was_ended_elsewhere(
        self,
        client: KwikClient,
        cookie_settings: BaseKwikSettings,
        regular_user: User,
        auth_store: InMemoryAuthSessionStore,
    ) -> None:
        """The cookie still leads to the session of the administrator. What has ended before keeps its time."""
        own = await log_in(client, cookie_settings)
        child = await act_as(client, own, regular_user)
        earlier = datetime.now(UTC) - SOON
        record = await session_of(child["access_token"], cookie_settings, auth_store)
        await auth_store.update(replace(record, revoked_at=earlier))
        assert (await client.post(LOGOUT_URL)).status_code == HTTPStatus.OK
        assert (await session_of(own["access_token"], cookie_settings, auth_store)).revoked_at is not None
        assert (await session_of(child["access_token"], cookie_settings, auth_store)).revoked_at == earlier


class TestOtherOrigins:
    """A page of another origin can neither read nor set the cookie."""

    @pytest.mark.parametrize("has_cookie", [True, False])
    async def test_every_route(
        self, settings: BaseKwikSettings, admin_user: User, regular_user: User, *, has_cookie: bool
    ) -> None:
        """With the cookie each refuses it before it has checked a password or changed a session."""
        store = InMemoryAuthSessionStore()
        changed = settings.model_copy(update={"REFRESH_TOKEN_COOKIE": COOKIE if has_cookie else None})
        own = await open_session(user_id=admin_user.id, settings=changed, store=store)
        child = await open_session(
            user_id=regular_user.id,
            impersonator_user_id=admin_user.id,
            parent_session_id=decode_payload(own.access_token)["sid"],
            settings=changed,
            store=store,
        )
        before = dict(store._sessions)
        requests = {
            LOGIN_URL: {"data": {"username": "nobody@example.com", "password": "wrong"}},
            REFRESH_URL: {"json": {"refresh_token": own.refresh_token}},
            IMPERSONATE_URL: {"params": {"user_id": regular_user.id}, "headers": bearer(own.access_token)},
            STOP_URL: {"headers": bearer(child.access_token)},
            LOGOUT_URL: {"json": {"refresh_token": own.refresh_token}},
        }
        app = application(changed, store).app
        async with running(app), KwikClient(app, headers=CROSS_SITE) as client:
            codes = [(await client.post(url, **arguments)).status_code for url, arguments in requests.items()]
        if has_cookie:
            assert codes == [HTTPStatus.FORBIDDEN] * len(requests)
            assert store._sessions == before
        else:
            assert codes == [HTTPStatus.UNAUTHORIZED, *[HTTPStatus.OK] * (len(requests) - 1)]


class TestOwnRoutes:
    """What an application calls: the two functions for the cookie, and the endpoint functions as before."""

    def request(self, **headers: str) -> Request:
        """Return a request."""
        raw = [(name.replace("_", "-").encode(), value.encode()) for name, value in headers.items()]
        return Request({"type": "http", "method": "POST", "path": "/", "headers": raw, "query_string": b""})

    async def test_send(self, cookie_settings: BaseKwikSettings, settings: BaseKwikSettings) -> None:
        """The cookie has the token and the body has not. The token that was given stays as it is."""
        store = InMemoryAuthSessionStore()
        token = await open_session(user_id=1, settings=cookie_settings, store=store)
        response = Response()
        sent = send_refresh_cookie(self.request(), response, token, settings=cookie_settings)
        assert sent == token.model_copy(update={"refresh_token": None})
        assert token.refresh_token in response.headers["set-cookie"]

        for same, values in ((token, settings), (sent, cookie_settings)):
            response = Response()
            assert send_refresh_cookie(self.request(), response, same, settings=values) is same
            assert "set-cookie" not in response.headers

    async def test_send_for_another_origin(self, cookie_settings: BaseKwikSettings) -> None:
        """It is refused there too, and no cookie is set."""
        token = await open_session(user_id=1, settings=cookie_settings, store=InMemoryAuthSessionStore())
        response = Response()
        with pytest.raises(OtherOriginError):
            send_refresh_cookie(self.request(sec_fetch_site="same-site"), response, token, settings=cookie_settings)
        assert "set-cookie" not in response.headers

    def test_send_a_token_that_has_expired(self, cookie_settings: BaseKwikSettings) -> None:
        """A store may end a session at the moment of the refresh: the cookie goes, without an error."""
        past = datetime.now(UTC) - SOON
        expired = create_refresh_token(
            user_id=1, session_id="session", token_id="any", expires_at=past, settings=cookie_settings
        )
        token, response = Token(access_token="any", token_type="bearer", refresh_token=expired), Response()
        assert send_refresh_cookie(self.request(), response, token, settings=cookie_settings).refresh_token is None
        assert "Max-Age=0" in response.headers["set-cookie"]

    async def test_delete(self, client: KwikClient, cookie_settings: BaseKwikSettings) -> None:
        """The answer has the deletion, and the client has no cookie any more."""
        await log_in(client, cookie_settings)
        assert_deletes(await client.post(f"{API}/own/forget"))
        assert not client.cookies

    async def test_the_endpoint_functions_as_before(
        self,
        client: KwikClient,
        cookie_settings: BaseKwikSettings,
        regular_user: User,
        auth_store: InMemoryAuthSessionStore,
    ) -> None:
        """Without the new arguments the token is in the body, and the session of the administrator goes on."""
        pair = await log_in(client, cookie_settings, f"{API}/own/access-token")
        child = await act_as(client, pair, regular_user, f"{API}/own/impersonate")
        headers = bearer(child["access_token"]) | CROSS_SITE
        stopped = (await client.post(f"{API}/own/stop_impersonating", headers=headers)).json()
        parent = await session_of(pair["refresh_token"], cookie_settings, auth_store)
        assert parent.revoked_at is None
        assert (await session_of(child["refresh_token"], cookie_settings, auth_store)).revoked_at is not None
        refreshed = await client.post(f"{API}/own/refresh", json={"refresh_token": stopped["refresh_token"]})
        assert refreshed.json()["refresh_token"] is not None
        left = await client.post(f"{API}/own/logout", headers=bearer(refreshed.json()["access_token"]) | CROSS_SITE)
        assert left.json() == {"msg": "Session revoked"}
        assert set_cookies(left) == []
        ended = await session_of(refreshed.json()["access_token"], cookie_settings, auth_store)
        assert ended.revoked_at is not None
        assert not client.cookies


class TestStart:
    """What the log says when the application starts."""

    @pytest.mark.parametrize("source", ["none", "store", "factory", "override"])
    async def test_a_cookie_without_sessions(
        self, cookie_settings: BaseKwikSettings, loguru_messages: list[str], source: str
    ) -> None:
        """Without a store there is no refresh token that could be in it."""
        store = InMemoryAuthSessionStore()
        app = application(cookie_settings, store if source == "store" else None).app
        if source == "factory":
            app.state.auth_session_store_factory = lambda *_: store
        if source == "override":
            app.dependency_overrides[_get_auth_session_store] = lambda: store
        async with running(app):
            pass
        lines = [message for message in loguru_messages if "KWIK_REFRESH_TOKEN_COOKIE" in message]
        assert len(lines) == (source == "none")

    @pytest.mark.parametrize("has_cookie", [True, False])
    async def test_the_origins(
        self, cookie_settings: BaseKwikSettings, loguru_messages: list[str], *, has_cookie: bool
    ) -> None:
        """A page of each can act as its visitors, so somebody may see one there that was forgotten."""
        origins = {"BACKEND_CORS_ORIGINS": [AnyHttpUrl(ORIGIN)], "REFRESH_TOKEN_COOKIE": COOKIE if has_cookie else None}
        app = application(cookie_settings.model_copy(update=origins), InMemoryAuthSessionStore()).app
        async with running(app):
            pass
        lines = [message for message in loguru_messages if ORIGIN in message and "act as" in message]
        assert len(lines) == has_cookie
