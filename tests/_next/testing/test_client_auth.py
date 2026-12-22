"""Tests for how IdentityAwareTestClient obtains the bearer token of a user."""

from __future__ import annotations

from http import HTTPStatus
from typing import TYPE_CHECKING
from unittest.mock import AsyncMock, Mock

import httpx2
import pytest
from fastapi import FastAPI
from sqlalchemy import func, select

from kwik._next.auth import InMemoryAuthSessionStore
from kwik._next.security import decode_token
from kwik._next.testing import IdentityAwareTestClient
from kwik._next.testing.client import KwikClient
from tests._next.testing.role_app import (
    ACT_PATH,
    CALLER_PATH,
    DatabaseAuthSessionStore,
    SavedAuthSession,
    database_store,
)

if TYPE_CHECKING:
    from fastapi import BackgroundTasks
    from sqlalchemy.ext.asyncio import AsyncSession

    from kwik._next.applications import Kwik
    from kwik.database import KwikAsyncSession
    from kwik.models import User
    from kwik.settings import BaseKwikSettings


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

    async def test_get_auth_token_is_alias(self, settings: BaseKwikSettings, admin_user: User) -> None:
        """`_get_auth_token` (the pre-1.14 private name) returns what `token_for` returns."""
        client = IdentityAwareTestClient(_plain_client(), settings, auth_session_store=InMemoryAuthSessionStore())

        assert await client._get_auth_token(admin_user) == await client.token_for(admin_user)

    async def test_get_auth_token_delegates_to_token_for(self, settings: BaseKwikSettings, admin_user: User) -> None:
        """A subclass overriding token_for also changes _get_auth_token."""
        sentinel = "overridden"

        class Custom(IdentityAwareTestClient):
            async def token_for(self, user: User) -> str:  # noqa: ARG002
                return sentinel

        assert await Custom(_plain_client(), settings)._get_auth_token(admin_user) == sentinel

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
