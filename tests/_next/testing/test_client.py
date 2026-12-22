"""Tests for IdentityAwareTestClient requests, and for what KwikClient does around the requests of a bound session."""

from __future__ import annotations

from http import HTTPStatus
from typing import TYPE_CHECKING
from unittest.mock import Mock

import httpx2
import pytest
from sqlalchemy import select, update
from sqlalchemy.orm.exc import DetachedInstanceError

from kwik._next.auth import InMemoryAuthSessionStore
from kwik._next.testing import IdentityAwareTestClient
from kwik._next.testing.client import CLIENT_ADDRESS, KwikClient
from kwik.models import Role
from tests._next.testing.role_app import (
    CALLER_PATH,
    CRASH,
    CRASH_PATH,
    HEALTH_PATH,
    HEALTHY,
    ROLES_PATH,
    count_roles,
    role_application,
)

if TYPE_CHECKING:
    from sqlalchemy.ext.asyncio import AsyncSession

    from kwik._next.applications import Kwik
    from kwik.database import KwikAsyncSession
    from kwik.models import User
    from kwik.settings import BaseKwikSettings

OLD = "kwik-test-client-old"
NEW = "kwik-test-client-new"
ADDED = "kwik-test-client-added"
UNFLUSHED = "not flushed"
OTHER_ADDRESS = ("10.0.0.2", 4242)
HEADER = "x-test"
ONE_ROLE = 1
# One callback for the first request, then two for each of the next two.
CALLBACK_RUNS = 5


@pytest.fixture(scope="session")
def kwik_app(role_app: Kwik) -> Kwik:
    """Send the requests to the application with endpoints on roles."""
    return role_app


@pytest.fixture
async def role(session: KwikAsyncSession, admin_user: User) -> Role:
    """Return a role the test's session holds."""
    role = Role(name=OLD, is_active=True, creator_user_id=admin_user.id)
    session.add(role)
    await session.flush()
    return role


@pytest.fixture
def identity_client(client: KwikClient) -> IdentityAwareTestClient:
    """Return an identity-aware client over the application with endpoints on roles."""
    return IdentityAwareTestClient(client)


class CountingStore(InMemoryAuthSessionStore):
    """An in-memory store that counts the sessions it creates."""

    def __init__(self) -> None:
        """Create an empty store."""
        super().__init__()
        self.created = 0

    async def create(self, session: object) -> None:
        """Count the session, then store it."""
        self.created += 1
        await super().create(session)


class TestIdentityAwareClientAuth:
    """Test authentication behavior in IdentityAwareTestClient."""

    async def test_successful_authentication_and_request(
        self, identity_client: IdentityAwareTestClient, regular_user: User
    ) -> None:
        """The request is made as the user."""
        response = await identity_client.get_as(regular_user, CALLER_PATH)

        assert response.status_code == HTTPStatus.OK
        assert response.json()["user_id"] == regular_user.id

    async def test_token_caching_behavior(self, client: KwikClient, regular_user: User) -> None:
        """Test that authentication tokens are cached and reused."""
        store = CountingStore()
        client.app.state.auth_session_store = store
        identity_client = IdentityAwareTestClient(client)

        response1 = await identity_client.get_as(regular_user, CALLER_PATH)
        assert response1.status_code == HTTPStatus.OK
        assert store.created == 1

        response2 = await identity_client.get_as(regular_user, CALLER_PATH)
        assert response2.status_code == HTTPStatus.OK
        assert store.created == 1  # the cached token

    async def test_the_headers_of_the_caller_are_sent_and_left_alone(
        self, settings: BaseKwikSettings, regular_user: User
    ) -> None:
        """Headers given to the request go with it, the credential replaces theirs, and the mapping is not changed."""
        wrapped = Mock(spec=httpx2.AsyncClient)
        identity_client = IdentityAwareTestClient(wrapped, settings)
        headers = {HEADER: "value", "authorization": "Bearer other"}

        await identity_client.get_as(regular_user, CALLER_PATH, headers=headers)

        sent = wrapped.get.call_args.kwargs["headers"]
        assert sent[HEADER] == "value"
        assert sent.get_list("authorization") == [f"Bearer {await identity_client.token_for(regular_user)}"]
        assert headers == {HEADER: "value", "authorization": "Bearer other"}


class TestIdentityAwareClientMethods:
    """Test HTTP method coverage in IdentityAwareTestClient."""

    async def test_patch_as_method(self, identity_client: IdentityAwareTestClient, regular_user: User) -> None:
        """Test the patch_as method functionality."""
        response = await identity_client.patch_as(regular_user, CALLER_PATH, json={"field": "value"})

        assert response.status_code == HTTPStatus.OK
        assert response.json()["method"] == "PATCH"

    @pytest.mark.parametrize("method", ["get", "post", "put", "patch", "delete"])
    async def test_each_method_sends_its_request_as_the_user(
        self, identity_client: IdentityAwareTestClient, regular_user: User, method: str
    ) -> None:
        """`<method>_as` sends the user's token with that HTTP method."""
        response = await getattr(identity_client, f"{method}_as")(regular_user, CALLER_PATH)

        assert response.json()["method"] == method.upper()
        assert response.json()["user_id"] == regular_user.id

    async def test_clear_token_cache_method(self, client: KwikClient, regular_user: User) -> None:
        """Clearing the cache makes the next request authenticate again."""
        store = CountingStore()
        client.app.state.auth_session_store = store
        identity_client = IdentityAwareTestClient(client)

        response1 = await identity_client.get_as(regular_user, CALLER_PATH)
        assert response1.status_code == HTTPStatus.OK
        assert store.created == 1

        response2 = await identity_client.get_as(regular_user, CALLER_PATH)
        assert response2.status_code == HTTPStatus.OK
        assert store.created == 1  # Still 1, used cache

        identity_client.clear_token_cache()

        response3 = await identity_client.get_as(regular_user, CALLER_PATH)
        assert response3.status_code == HTTPStatus.OK
        expected_auth_count = 2  # Increased to 2, re-authenticated
        assert store.created == expected_auth_count


class TestPendingChanges:
    """The application does not see what the test's session has not flushed, so the client refuses to send."""

    async def test_an_added_object_fails_the_request(
        self, client: KwikClient, session: KwikAsyncSession, admin_user: User
    ) -> None:
        """An object that was added and not flushed is named."""
        session.add(Role(name=NEW, is_active=True, creator_user_id=admin_user.id))

        with pytest.raises(pytest.fail.Exception, match=rf"(?s){UNFLUSHED}.*added: Role"):
            await client.get(HEALTH_PATH)

        await session.flush()
        assert (await client.get(HEALTH_PATH)).json() == HEALTHY

    async def test_a_deleted_object_fails_the_request(
        self, client: KwikClient, session: KwikAsyncSession, role: Role
    ) -> None:
        """An object marked for deletion and not flushed is named by its key."""
        await session.delete(role)

        with pytest.raises(pytest.fail.Exception, match=rf"(?s){UNFLUSHED}.*deleted: Role \({role.id}\)"):
            await client.get(HEALTH_PATH)

    async def test_a_modified_object_fails_the_request(
        self, client: KwikClient, session: KwikAsyncSession, role: Role
    ) -> None:
        """A changed object is named with the attributes that changed, and the application is not called."""
        role.name = NEW

        with pytest.raises(pytest.fail.Exception, match=rf"(?s){UNFLUSHED}.*modified: Role \({role.id}\): name"):
            await client.put(f"{ROLES_PATH}/{role.id}", params={"name": ADDED})

        assert role.name == NEW
        await session.flush()
        assert await count_roles(session, ADDED) == 0

    async def test_every_object_is_listed(
        self, client: KwikClient, session: KwikAsyncSession, role: Role, admin_user: User
    ) -> None:
        """One failure names all the objects."""
        role.is_active = False
        session.add(Role(name=NEW, is_active=True, creator_user_id=admin_user.id))

        with pytest.raises(pytest.fail.Exception) as raised:
            await client.get(HEALTH_PATH)

        assert "added: Role" in str(raised.value)
        assert f"modified: Role ({role.id}): is_active" in str(raised.value)

    async def test_an_assignment_that_changes_nothing_passes(self, client: KwikClient, role: Role) -> None:
        """Assigning the value an attribute has already is no change."""
        role.name = OLD

        assert (await client.get(HEALTH_PATH)).status_code == HTTPStatus.OK

    async def test_a_request_as_a_user_fails_too(self, client: KwikClient, role: Role, regular_user: User) -> None:
        """The flush that `token_for` makes does not hide the test's own changes, on the first request or later."""
        client.app.state.auth_session_store = InMemoryAuthSessionStore()
        identity_client = IdentityAwareTestClient(client)
        role.name = NEW

        for _ in range(2):
            with pytest.raises(pytest.fail.Exception, match=UNFLUSHED):
                await identity_client.get_as(regular_user, CALLER_PATH)


class TestRefreshAfterRequests:
    """What a request changed shows in the objects the test holds."""

    async def test_columns_are_current_after_a_request(
        self, client: KwikClient, session: KwikAsyncSession, role: Role
    ) -> None:
        """The application writes through its own session; the held object shows the new value."""
        role_id = role.id

        response = await client.put(f"{ROLES_PATH}/{role_id}", params={"name": NEW})

        assert response.status_code == HTTPStatus.OK
        assert role.name == NEW
        assert role.id == role_id
        assert await count_roles(session, NEW) == ONE_ROLE

    async def test_a_deleted_row_leaves_the_session(
        self, client: KwikClient, session: KwikAsyncSession, role: Role
    ) -> None:
        """The object of a row the application deleted raises when read, except for its key."""
        await client.delete(f"{ROLES_PATH}/{role.id}")

        assert await session.get(Role, role.id) is None
        with pytest.raises(DetachedInstanceError):
            _ = role.name

    async def test_objects_are_current_after_a_request_the_application_fails(
        self, client: KwikClient, role: Role
    ) -> None:
        """An exception of the application comes out of the request, and what it committed before shows."""
        with pytest.raises(RuntimeError, match=CRASH):
            await client.put(f"{CRASH_PATH}/{role.id}", params={"name": NEW})

        assert role.name == NEW

    async def test_a_streamed_response_refreshes_too(self, client: KwikClient, role: Role) -> None:
        """`stream` goes the same way: the application has finished when the block is entered."""
        async with client.stream("PUT", f"{ROLES_PATH}/{role.id}", params={"name": NEW}) as response:
            assert role.name == NEW
            await response.aread()


class TestAfterRequest:
    """Callbacks registered with `after_request` run between the response and the refresh."""

    async def test_callbacks_write_on_the_session_of_the_test(
        self, client: KwikClient, session: KwikAsyncSession, role: Role
    ) -> None:
        """They run in order, after the application; their writes are flushed, and held objects show them."""
        seen: list[tuple[str, str | None]] = []

        async def add_role(on: AsyncSession) -> None:
            assert on is session
            seen.append(("add", await on.scalar(select(Role.name).where(Role.id == role.id))))
            on.add(Role(name=ADDED, is_active=True, creator_user_id=role.creator_user_id))

        async def rename_role(on: AsyncSession) -> None:
            seen.append(("rename", await on.scalar(select(Role.name).where(Role.id == role.id))))
            await on.execute(
                update(Role).where(Role.id == role.id).values(name=ADDED),
                execution_options={"synchronize_session": False},
            )

        client.after_request(add_role)
        client.after_request(rename_role)
        await client.put(f"{ROLES_PATH}/{role.id}", params={"name": NEW})

        assert seen == [("add", NEW), ("rename", NEW)]
        assert role.name == ADDED
        assert not session.new
        await client.get(HEALTH_PATH)
        assert [name for name, _ in seen] == ["add", "rename", "add", "rename"]

    async def test_callbacks_run_when_the_application_fails(self, client: KwikClient, role: Role) -> None:
        """A writer that buffers during the request can still write after one that failed."""
        ran: list[bool] = []

        async def callback(_session: AsyncSession) -> None:
            ran.append(True)

        client.after_request(callback)
        with pytest.raises(RuntimeError, match=CRASH):
            await client.put(f"{CRASH_PATH}/{role.id}", params={"name": NEW})

        assert ran == [True]

    async def test_a_client_without_a_session_takes_no_callbacks(self, role_app: Kwik) -> None:
        """Without a session there is nothing to call them with; the registration says so."""

        async def callback(_session: AsyncSession) -> None:
            pytest.fail("never called")

        async with KwikClient(role_app.app) as unbound:
            assert unbound.kwik_session is None
            with pytest.raises(RuntimeError, match="client fixture"):
                unbound.after_request(callback)


class TestSibling:
    """A sibling is a second client of the same application and test."""

    async def test_it_calls_the_application_from_another_address(self, client: KwikClient, regular_user: User) -> None:
        """Only the peer address differs from the client's."""
        sibling = client.sibling(client_address=OTHER_ADDRESS)

        assert isinstance(sibling, KwikClient)
        assert sibling.app is client.app
        own = await IdentityAwareTestClient(client).get_as(regular_user, CALLER_PATH)
        other = await IdentityAwareTestClient(sibling).get_as(regular_user, CALLER_PATH)
        assert own.json()["peer"] == list(CLIENT_ADDRESS)
        assert other.json()["peer"] == list(OTHER_ADDRESS)

    async def test_it_shares_the_binding(self, client: KwikClient, session: KwikAsyncSession, role: Role) -> None:
        """The session, its checks, the refresh and the callbacks are the client's, also those registered later."""
        ran: list[bool] = []

        async def callback(_session: AsyncSession) -> None:
            ran.append(True)

        sibling = client.sibling(client_address=OTHER_ADDRESS)
        client.after_request(callback)

        await sibling.put(f"{ROLES_PATH}/{role.id}", params={"name": NEW})
        assert sibling.kwik_session is session
        assert role.name == NEW
        assert ran == [True]

        sibling.after_request(callback)
        with pytest.raises(RuntimeError, match=CRASH):
            await sibling.put(f"{CRASH_PATH}/{role.id}", params={"name": ADDED})
        assert role.name == ADDED
        await client.get(HEALTH_PATH)
        assert len(ran) == CALLBACK_RUNS

        role.name = OLD
        with pytest.raises(pytest.fail.Exception, match=UNFLUSHED):
            await sibling.get(HEALTH_PATH)

    async def test_it_has_headers_and_cookies_of_its_own(self, client: KwikClient) -> None:
        """What a test sets on the client does not reach the sibling, nor the other way round."""
        client.headers[HEADER] = "client"
        client.cookies.set("name", "client")

        sibling = client.sibling(client_address=OTHER_ADDRESS)
        sibling.cookies.set("other", "sibling")

        assert HEADER not in sibling.headers
        assert "name" not in sibling.cookies
        assert "other" not in client.cookies

    async def test_it_is_built_with_the_arguments_of_the_client(self, settings: BaseKwikSettings) -> None:
        """The arguments the client was made with, `raise_server_exceptions` included, make the sibling."""
        app = role_application(settings).app
        async with KwikClient(
            app, raise_server_exceptions=False, base_url="http://other.test", headers={HEADER: "value"}
        ) as client:
            sibling = client.sibling(client_address=OTHER_ADDRESS)

            assert sibling.base_url == client.base_url
            assert sibling.headers[HEADER] == "value"
            # Without a lifespan the application has no settings and no session factory: an error, here a response.
            response = await sibling.get(ROLES_PATH, params={"name": OLD})
            assert response.status_code == HTTPStatus.INTERNAL_SERVER_ERROR
