"""Tests for how IdentityAwareTestClient obtains the bearer token of a user."""

from __future__ import annotations

from datetime import UTC, datetime
from http import HTTPStatus
from typing import TYPE_CHECKING
from unittest.mock import AsyncMock, Mock

import httpx2
import pytest
from fastapi import FastAPI
from sqlalchemy import func, select

from kwik.auth import InMemoryAuthSessionStore
from kwik.security import decode_token
from kwik.testing import IdentityAwareTestClient
from kwik.testing.client import KwikClient
from tests.testing.role_app import (
    ACT_PATH,
    CALLER_PATH,
    IMPERSONATION_PATH,
    DatabaseAuthSessionStore,
    SavedAuthSession,
    database_store,
)

if TYPE_CHECKING:
    from collections.abc import Callable

    from fastapi import BackgroundTasks
    from sqlalchemy.ext.asyncio import AsyncSession

    from kwik.applications import Kwik
    from kwik.database import KwikAsyncSession
    from kwik.models import User
    from kwik.settings import BaseKwikSettings
    from kwik.testing.fixtures.factories import UserFactory


@pytest.fixture(scope="session")
def kwik_app(role_app: Kwik) -> Kwik:
    """Send the requests to the application with endpoints on roles."""
    return role_app


def _plain_client() -> Mock:
    """Return a client without an application, as one that calls a server elsewhere."""
    return Mock(spec=httpx2.AsyncClient)


async def _saved_sessions(session: KwikAsyncSession, user_id: int) -> int:
    """Return how many auth sessions of the user are in the database."""
    statement = select(func.count()).select_from(SavedAuthSession).where(SavedAuthSession.user_id == user_id)
    return await session.scalar(statement) or 0


class TestTokenFor:
    """token_for mints tokens from settings instead of posting the password form."""

    async def test_mints_token_from_settings_without_posting(
        self, settings: BaseKwikSettings, admin_user: User
    ) -> None:
        """With settings the client never posts: it signs a token for the user id."""
        mock_client = _plain_client()
        mock_client.post = AsyncMock(side_effect=AssertionError("must not post"))

        token = await IdentityAwareTestClient(mock_client, settings).token_for(admin_user)

        payload = decode_token(token=token, settings=settings)
        assert payload.sub == admin_user.id
        assert payload.sid is None

    async def test_opens_session_when_store_given(self, settings: BaseKwikSettings, admin_user: User) -> None:
        """With a store the token carries the id of a freshly opened session."""
        store = InMemoryAuthSessionStore()

        token = await IdentityAwareTestClient(_plain_client(), settings, auth_session_store=store).token_for(admin_user)

        record = await store.get(decode_token(token=token, settings=settings).sid)
        assert record is not None
        assert record.user_id == admin_user.id

    async def test_caches_per_user(self, settings: BaseKwikSettings, admin_user: User, regular_user: User) -> None:
        """A user gets one session; asking again returns the same token."""
        client = IdentityAwareTestClient(_plain_client(), settings, auth_session_store=InMemoryAuthSessionStore())

        first = await client.token_for(admin_user)

        assert await client.token_for(admin_user) == first
        assert await client.token_for(regular_user) != first

    async def test_clear_token_cache_mints_a_new_token(self, settings: BaseKwikSettings, admin_user: User) -> None:
        """After clear_token_cache the next call opens a new session."""
        client = IdentityAwareTestClient(_plain_client(), settings, auth_session_store=InMemoryAuthSessionStore())
        first = await client.token_for(admin_user)

        client.clear_token_cache()

        assert await client.token_for(admin_user) != first

    async def test_authenticated_request_uses_minted_token(self, settings: BaseKwikSettings, admin_user: User) -> None:
        """get_as sends the minted token as the bearer credential."""
        mock_client = _plain_client()
        client = IdentityAwareTestClient(mock_client, settings)

        await client.get_as(admin_user, "/endpoint")

        headers = mock_client.get.call_args.kwargs["headers"]
        assert headers["Authorization"] == f"Bearer {await client.token_for(admin_user)}"

    async def test_without_settings_the_error_says_how_to_give_them(self, admin_user: User) -> None:
        """No settings and no running application: there is no password form to fall back on."""
        async with KwikClient(FastAPI()) as client:
            with pytest.raises(RuntimeError, match="pass settings"):
                await IdentityAwareTestClient(client).token_for(admin_user)


class TestApplicationStore:
    """Without a store of its own the client opens the session in the store the application checks."""

    async def test_reads_settings_and_store_from_the_application(
        self, client: KwikClient, settings: BaseKwikSettings, admin_user: User
    ) -> None:
        """Given neither settings nor a store, the client uses the application's."""
        store = InMemoryAuthSessionStore()
        client.app.state.auth_session_store = store
        identity_client = IdentityAwareTestClient(client)

        token = await identity_client.token_for(admin_user)

        session_id = decode_token(token=token, settings=settings).sid
        assert session_id is not None
        assert await store.get(session_id) is not None
        assert (await identity_client.get_as(admin_user, CALLER_PATH)).status_code == HTTPStatus.OK

    async def test_an_application_without_a_store_gets_a_token_without_a_session(
        self, client: KwikClient, settings: BaseKwikSettings, admin_user: User
    ) -> None:
        """The token is signed alone, and the application accepts it."""
        identity_client = IdentityAwareTestClient(client)

        assert decode_token(token=await identity_client.token_for(admin_user), settings=settings).sid is None
        assert (await identity_client.get_as(admin_user, CALLER_PATH)).status_code == HTTPStatus.OK

    async def test_a_store_on_the_database_session_writes_through_the_session_of_the_test(
        self, client: KwikClient, session: KwikAsyncSession, regular_user: User
    ) -> None:
        """The factory gets the test's session; what the store adds is flushed, so the application finds it."""
        client.app.state.auth_session_store_factory = database_store
        identity_client = IdentityAwareTestClient(client)

        await identity_client.token_for(regular_user)
        assert not session.new
        assert await _saved_sessions(session, regular_user.id) == 1

        response = await identity_client.get_as(regular_user, CALLER_PATH)
        assert response.json()["user_id"] == regular_user.id
        assert await _saved_sessions(session, regular_user.id) == 1

    @pytest.mark.parametrize("given", [False, True])
    async def test_an_endpoint_cannot_have_a_token_written_through_the_session_of_the_test(
        self, client: KwikClient, session: KwikAsyncSession, regular_user: User, admin_user: User, *, given: bool
    ) -> None:
        """Its own transaction would end the test's with it; one made before works, and so does one of a callback."""
        client.app.state.auth_session_store_factory = database_store
        store = DatabaseAuthSessionStore(session) if given else None
        identity_client = IdentityAwareTestClient(client, auth_session_store=store)
        await identity_client.token_for(regular_user)
        await session.commit()
        statuses: list[int] = []

        async def act(_background: BackgroundTasks) -> None:
            statuses.append((await identity_client.get_as(regular_user, CALLER_PATH)).status_code)
            for make in (identity_client.token_for(admin_user), identity_client.get_as(admin_user, CALLER_PATH)):
                with pytest.raises(pytest.fail.Exception, match=r"token.*before the request"):
                    await make

        async def callback(_session: AsyncSession) -> None:
            statuses.append((await identity_client.get_as(admin_user, CALLER_PATH)).status_code)

        client.app.state.act = act
        client.after_request(callback)
        await client.post(ACT_PATH)

        assert statuses == [HTTPStatus.OK] * 2
        await session.commit()

    async def test_an_endpoint_can_have_a_token_of_the_shared_store_made(
        self, client: KwikClient, regular_user: User
    ) -> None:
        """The store that the application has for all its requests does not use the session of the test."""
        client.app.state.auth_session_store = InMemoryAuthSessionStore()
        statuses: list[int] = []

        async def act(_background: BackgroundTasks) -> None:
            statuses.append((await IdentityAwareTestClient(client).get_as(regular_user, CALLER_PATH)).status_code)

        client.app.state.act = act
        await client.post(ACT_PATH)

        assert statuses == [HTTPStatus.OK]

    async def test_a_given_store_on_the_session_of_the_test_is_flushed_too(
        self, client: KwikClient, session: KwikAsyncSession, regular_user: User
    ) -> None:
        """A store passed to the client wins over the application's, and its writes are flushed."""
        client.app.state.auth_session_store = InMemoryAuthSessionStore()
        store = DatabaseAuthSessionStore(session)
        identity_client = IdentityAwareTestClient(client, auth_session_store=store)

        await identity_client.token_for(regular_user)

        assert not session.new
        assert await _saved_sessions(session, regular_user.id) == 1

    async def test_a_store_factory_needs_a_client_with_a_session(
        self, settings: BaseKwikSettings, admin_user: User
    ) -> None:
        """A client without a test session has nothing to build the store on; the error says so."""
        app = FastAPI()
        app.state.auth_session_store_factory = database_store
        async with KwikClient(app) as client:
            with pytest.raises(RuntimeError, match="auth_session_store"):
                await IdentityAwareTestClient(client, settings).token_for(admin_user)


def _without_a_store(_client: KwikClient) -> None:
    """Leave the application as it is: its tokens stand for no session."""


def _with_a_shared_store(client: KwikClient) -> None:
    """Give the application one store for all its requests."""
    client.app.state.auth_session_store = InMemoryAuthSessionStore()


def _with_a_store_on_the_database(client: KwikClient) -> None:
    """Have the application build a store on the session of each request."""
    client.app.state.auth_session_store_factory = database_store


class TestImpersonation:
    """With `impersonator` a request has the account of the user, and says who impersonates them, as in production."""

    @pytest.mark.parametrize("prepare", [_without_a_store, _with_a_shared_store, _with_a_store_on_the_database])
    async def test_a_route_sees_both_users(
        self,
        client: KwikClient,
        identity_aware_client: IdentityAwareTestClient,
        regular_user: User,
        admin_user: User,
        prepare: Callable[[KwikClient], None],
    ) -> None:
        """Whatever store the application has, if any, it accepts the token."""
        prepare(client)

        response = await identity_aware_client.get_as(regular_user, IMPERSONATION_PATH, impersonator=admin_user)

        assert response.status_code == HTTPStatus.OK
        assert response.json() == {"user_id": regular_user.id, "impersonator": str(admin_user.id)}

    @pytest.mark.parametrize("method", ["get", "post", "put", "patch", "delete"])
    async def test_each_method_takes_the_impersonator(
        self, identity_aware_client: IdentityAwareTestClient, regular_user: User, admin_user: User, method: str
    ) -> None:
        """And without one the same user is there on their own again."""
        send = getattr(identity_aware_client, f"{method}_as")

        impersonated = await send(regular_user, IMPERSONATION_PATH, impersonator=admin_user)
        own = await send(regular_user, IMPERSONATION_PATH)

        assert impersonated.json()["impersonator"] == str(admin_user.id)
        assert own.json() == {"user_id": regular_user.id, "impersonator": ""}

    async def test_the_session_ends_with_that_of_the_impersonator(
        self,
        client: KwikClient,
        identity_aware_client: IdentityAwareTestClient,
        settings: BaseKwikSettings,
        regular_user: User,
        admin_user: User,
    ) -> None:
        """It is a child of the session in which the client sends requests as the impersonator."""
        store = client.app.state.auth_session_store = InMemoryAuthSessionStore()
        own = decode_token(token=await identity_aware_client.token_for(admin_user), settings=settings)
        await identity_aware_client.get_as(regular_user, IMPERSONATION_PATH, impersonator=admin_user)

        await store.revoke(own.sid, at=datetime.now(UTC))

        response = await identity_aware_client.get_as(regular_user, IMPERSONATION_PATH, impersonator=admin_user)
        assert response.status_code == HTTPStatus.UNAUTHORIZED

    async def test_who_may_not_impersonate_is_refused(
        self, identity_aware_client: IdentityAwareTestClient, regular_user: User, admin_user: User
    ) -> None:
        """The token can be made, and the application answers it as in production."""
        response = await identity_aware_client.get_as(admin_user, IMPERSONATION_PATH, impersonator=regular_user)

        assert response.status_code == HTTPStatus.UNAUTHORIZED

    async def test_each_impersonator_has_a_token(
        self,
        identity_aware_client: IdentityAwareTestClient,
        settings: BaseKwikSettings,
        regular_user: User,
        admin_user: User,
        user_factory: UserFactory,
    ) -> None:
        """The tokens of a user are kept by who impersonates them, and that of nobody apart."""
        user = await user_factory()
        impersonators = (None, regular_user, admin_user)

        tokens = [await identity_aware_client.token_for(user, impersonator=one) for one in impersonators]

        claims = [decode_token(token=token, settings=settings) for token in tokens]
        assert [one.sub for one in claims] == [user.id] * len(impersonators)
        assert [one.kwik_impersonate for one in claims] == ["", str(regular_user.id), str(admin_user.id)]
        assert [await identity_aware_client.token_for(user, impersonator=one) for one in impersonators] == tokens

    async def test_a_subclass_with_the_old_signature_of_token_for_goes_on(
        self, settings: BaseKwikSettings, regular_user: User
    ) -> None:
        """An application may have a `token_for` of its own, which knows of no impersonator."""

        class OwnTokens(IdentityAwareTestClient):
            async def token_for(self, user: User) -> str:
                return f"token-of-{user.id}"

        mock_client = _plain_client()

        await OwnTokens(mock_client, settings).get_as(regular_user, "/endpoint")

        assert mock_client.get.call_args.kwargs["headers"]["Authorization"] == f"Bearer token-of-{regular_user.id}"
