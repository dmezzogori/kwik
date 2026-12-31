"""Tests for IdentityAwareTestClient requests, and for what KwikClient does around the requests of a bound session."""

import asyncio
from http import HTTPStatus
from typing import TYPE_CHECKING
from unittest.mock import Mock

import anyio
import httpx2
import pytest
from fastapi import FastAPI
from sqlalchemy import event, select, text, update
from sqlalchemy.exc import PendingRollbackError, StatementError
from sqlalchemy.orm import Session, with_loader_criteria
from sqlalchemy.orm.exc import DetachedInstanceError
from starlette.middleware.base import BaseHTTPMiddleware

from kwik.auth import InMemoryAuthSessionStore
from kwik.database import after_commit
from kwik.runner import AsyncRunner
from kwik.testing import IdentityAwareTestClient
from kwik.testing.client import CLIENT_ADDRESS, KwikClient
from tests.app_models import Role
from tests.testing.role_app import (
    ACT_PATH,
    ASLEEP_PATH,
    CALLER_PATH,
    CRASH,
    CRASH_PATH,
    HEALTH_PATH,
    HEALTHY,
    HELD_PATH,
    ROLES_PATH,
    SLEEP,
    count_roles,
    role_application,
)

if TYPE_CHECKING:
    from collections.abc import Awaitable, Callable, Generator
    from contextlib import AbstractAsyncContextManager

    from fastapi import BackgroundTasks, Request, Response
    from sqlalchemy.ext.asyncio import AsyncEngine, AsyncSession
    from sqlalchemy.orm import ORMExecuteState
    from starlette.middleware.base import RequestResponseEndpoint

    from kwik.applications import Kwik
    from kwik.database import KwikAsyncSession
    from kwik.settings import BaseKwikSettings
    from tests.app_models import User

OLD = "kwik-test-client-old"
NEW = "kwik-test-client-new"
ADDED = "kwik-test-client-added"
UNFLUSHED = "not flushed"
OVERLAPPING = "concurrent_client"
STILL_RUNNING = "is still running.*await the request first.*what the application starts has to end before its request"
MADE_IN = "before the one it is made in"
CALLBACK_FAILURE = "the callback failed"
LONG_ENOUGH_SECONDS = 60
# A refusal comes at once; past this many seconds a request was sent that should have been refused.
REFUSED_WITHIN_SECONDS = 10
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


async def cancelled_by_asyncio(send: Callable[[], Awaitable[object]], state: object) -> BaseException | None:
    """Send a request that `asyncio.timeout` cancels when the application calls `reached`; return its error."""
    loop = asyncio.get_running_loop()
    timeout = asyncio.timeout(LONG_ENOUGH_SECONDS)
    state.reached = lambda: loop.call_soon(timeout.reschedule, loop.time())

    async def send_with_timeout() -> None:
        async with timeout:
            await send()

    with pytest.raises(TimeoutError) as raised:
        await send_with_timeout()
    return raised.value.__cause__


async def cancelled_by_anyio(send: Callable[[], Awaitable[object]], state: object) -> None:
    """Send a request that `anyio.move_on_after` cancels when the application calls `reached`."""
    with anyio.move_on_after(LONG_ENOUGH_SECONDS) as scope:
        state.reached = lambda: setattr(scope, "deadline", anyio.current_time())
        await send()
        pytest.fail("the request was not cancelled")
    assert scope.cancelled_caught


@pytest.fixture
def soft_delete() -> Generator[None]:
    """Hide inactive roles from every query, as an application with soft deletes does."""

    def hide(state: ORMExecuteState) -> None:
        if state.is_select and not state.is_column_load and not state.is_relationship_load:
            state.statement = state.statement.options(with_loader_criteria(Role, Role.is_active.is_(True)))

    event.listen(Session, "do_orm_execute", hide)
    try:
        yield
    finally:
        event.remove(Session, "do_orm_execute", hide)


@pytest.fixture
async def end_backend(session: KwikAsyncSession, engine: AsyncEngine) -> Callable[[], Awaitable[None]]:
    """Return a function that ends the server's side of the test's connection, where a statement may still run."""
    backend = await session.scalar(text("SELECT pg_backend_pid()"))

    async def end() -> None:
        async with engine.connect() as connection:
            await connection.execute(text("SELECT pg_terminate_backend(:backend)"), {"backend": backend})

    return end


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

        with pytest.raises(pytest.fail.Exception, match=rf"(?s){UNFLUSHED}.*added: {Role.__name__}"):
            await client.get(HEALTH_PATH)

        await session.flush()
        assert (await client.get(HEALTH_PATH)).json() == HEALTHY

    async def test_a_deleted_object_fails_the_request(
        self, client: KwikClient, session: KwikAsyncSession, role: Role
    ) -> None:
        """An object marked for deletion and not flushed is named by its key."""
        await session.delete(role)

        with pytest.raises(pytest.fail.Exception, match=rf"(?s){UNFLUSHED}.*deleted: {Role.__name__} \({role.id}\)"):
            await client.get(HEALTH_PATH)

    async def test_a_modified_object_fails_the_request(
        self, client: KwikClient, session: KwikAsyncSession, role: Role
    ) -> None:
        """A changed object is named with the attributes that changed, and the application is not called."""
        role.name = NEW

        with pytest.raises(
            pytest.fail.Exception, match=rf"(?s){UNFLUSHED}.*modified: {Role.__name__} \({role.id}\): name"
        ):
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

        assert f"added: {Role.__name__}" in str(raised.value)
        assert f"modified: {Role.__name__} ({role.id}): is_active" in str(raised.value)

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

    @pytest.mark.usefixtures("soft_delete")
    async def test_a_soft_deleted_object_can_still_be_read(self, client: KwikClient, role: Role) -> None:
        """A filter hides the row from every query, but it exists: the held object shows what the request did."""
        await client.put(f"{ROLES_PATH}/{role.id}/deactivation")

        assert role.is_active is False
        assert role.name == OLD

    @pytest.mark.parametrize("cancelled", [cancelled_by_asyncio, cancelled_by_anyio])
    async def test_objects_are_current_after_a_cancelled_request(
        self, client: KwikClient, session: KwikAsyncSession, role: Role, cancelled: Callable[..., Awaitable[object]]
    ) -> None:
        """What the application committed before the cancellation shows, and the callbacks ran."""
        ran: list[bool] = []

        async def callback(_session: AsyncSession) -> None:
            ran.append(True)

        client.after_request(callback)
        client.app.state.release = asyncio.Event()

        await cancelled(lambda: client.put(f"{HELD_PATH}/{role.id}", params={"name": NEW}), client.app.state)

        assert role.name == NEW
        assert ran == [True]
        assert await count_roles(session, NEW) == ONE_ROLE
        assert (await client.get(HEALTH_PATH)).json() == HEALTHY

    @pytest.mark.parametrize("cancelled", [cancelled_by_asyncio, cancelled_by_anyio])
    async def test_a_cancellation_inside_a_statement_leaves_no_stale_value(
        self,
        client: KwikClient,
        session: KwikAsyncSession,
        role: Role,
        end_backend: Callable[[], Awaitable[None]],
        cancelled: Callable[..., Awaitable[object]],
    ) -> None:
        """The connection is lost with the statement: the cancellation comes out, and held objects cannot be read."""

        def reached(*arguments: object) -> None:
            if arguments[2] == SLEEP:
                client.app.state.reached()

        event.listen(session.get_bind(), "before_cursor_execute", reached)
        error = await cancelled(lambda: client.get(ASLEEP_PATH), client.app.state)
        await end_backend()

        if error is not None:
            assert isinstance(error, asyncio.CancelledError)
            assert "could not be read again" in "".join(error.__notes__)
        with pytest.raises(PendingRollbackError):
            _ = role.name
        with pytest.raises(PendingRollbackError):
            await session.scalar(select(Role.name))

    async def test_a_session_in_no_transaction_is_in_none_after_a_request(
        self, client: KwikClient, session: KwikAsyncSession, role: Role
    ) -> None:
        """So the test can roll back without losing the next request, and what waits for its commit goes on waiting."""
        committed: list[bool] = []
        await session.commit()
        after_commit(session, committed.append, True)  # noqa: FBT003 - the argument of `append`

        await client.put(f"{ROLES_PATH}/{role.id}", params={"name": NEW})
        assert role.name == NEW
        assert not session.in_transaction()
        await client.put(f"{ROLES_PATH}/{role.id}", params={"name": ADDED})
        await session.rollback()
        assert await count_roles(session, ADDED) == ONE_ROLE

        assert committed == []
        await session.commit()
        assert committed == [True]

    @pytest.mark.parametrize("rolls_back", [False, True])
    async def test_what_waits_for_a_commit_goes_on_waiting(
        self, client: KwikClient, session: KwikAsyncSession, role: Role, *, rolls_back: bool
    ) -> None:
        """The refresh is no commit of the test: only its next one runs the callback, and its rollback drops it."""
        committed: list[bool] = []
        await session.commit()
        after_commit(session, committed.append, True)  # noqa: FBT003 - the argument of `append`

        await client.put(f"{ROLES_PATH}/{role.id}", params={"name": NEW})
        assert await session.run_sync(lambda sync_session: sync_session.scalar(select(Role.name))) is not None
        assert committed == []
        if rolls_back:
            await session.rollback()

        await session.commit()
        assert committed == ([] if rolls_back else [True])

    async def test_a_handler_of_commits_queues_nothing_at_the_refresh(
        self, client: KwikClient, session: KwikAsyncSession, role: Role
    ) -> None:
        """A callback that an application's handler registers runs for the commits of the test, not for this one."""
        committed: list[str] = []
        await session.commit()
        event.listen(session.sync_session, "after_commit", lambda on: after_commit(on, committed.append, role.name))

        await client.get(HEALTH_PATH)
        assert committed == []

        await session.commit()
        assert committed == [OLD]

    @pytest.mark.parametrize("begin", ["begin", "begin nested", "add and expunge", "assign the same"])
    async def test_a_transaction_that_sent_nothing_is_left_like_that(
        self, client: KwikClient, session: KwikAsyncSession, role: Role, begin: str
    ) -> None:
        """No savepoint is around the requests, so a rollback discards none of them, and the transaction goes on."""
        await session.commit()
        if begin == "begin":
            await session.begin()
        elif begin == "begin nested":
            await session.begin_nested()
        elif begin == "add and expunge":
            added = Role(name=ADDED, is_active=True, creator_user_id=role.creator_user_id)
            session.add(added)
            session.expunge(added)
        else:
            role.name = OLD
        transaction = session.get_transaction()
        assert transaction is not None

        await client.put(f"{ROLES_PATH}/{role.id}", params={"name": NEW})
        await client.post(ROLES_PATH, params={"name": ADDED, "creator_id": role.creator_user_id})
        assert role.name == NEW
        assert transaction.is_active
        await transaction.rollback()

        assert await count_roles(session, NEW) == ONE_ROLE
        assert await count_roles(session, ADDED) == ONE_ROLE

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
            on.add(Role(name=f"{ADDED}-{len(seen)}", is_active=True, creator_user_id=role.creator_user_id))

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

    async def test_what_a_callback_adds_is_not_committed(
        self, client: KwikClient, session: KwikAsyncSession, role: Role
    ) -> None:
        """The flush is in a transaction that stays open, so a rollback of the test discards it."""

        async def add_role(on: AsyncSession) -> None:
            on.add(Role(name=ADDED, is_active=True, creator_user_id=role.creator_user_id))

        await session.commit()
        client.after_request(add_role)
        await client.get(HEALTH_PATH)
        assert await count_roles(session, ADDED) == ONE_ROLE

        await session.rollback()
        assert await count_roles(session, ADDED) == 0

    async def test_callbacks_run_when_the_application_fails(self, client: KwikClient, role: Role) -> None:
        """A writer that buffers during the request can still write after one that failed."""
        ran: list[bool] = []

        async def callback(_session: AsyncSession) -> None:
            ran.append(True)

        client.after_request(callback)
        with pytest.raises(RuntimeError, match=CRASH):
            await client.put(f"{CRASH_PATH}/{role.id}", params={"name": NEW})

        assert ran == [True]

    async def test_a_failing_callback_does_not_hide_the_failure_of_the_application(
        self, client: KwikClient, role: Role
    ) -> None:
        """The application's exception comes out, with the callback's as a note; no held value is stale."""

        async def callback(_session: AsyncSession) -> None:
            raise ValueError(CALLBACK_FAILURE)

        client.after_request(callback)
        with pytest.raises(RuntimeError, match=CRASH) as raised:
            await client.put(f"{CRASH_PATH}/{role.id}", params={"name": NEW})

        assert CALLBACK_FAILURE in "".join(raised.value.__notes__)
        with pytest.raises(StatementError, match="MissingGreenlet"):
            _ = role.name

    async def test_the_failure_of_a_callback_comes_out_of_the_request(self, client: KwikClient, role: Role) -> None:
        """When the application succeeded the callback's exception is the request's; no held value is stale."""

        async def callback(_session: AsyncSession) -> None:
            pytest.fail(CALLBACK_FAILURE)

        client.after_request(callback)
        with pytest.raises(pytest.fail.Exception, match=CALLBACK_FAILURE):
            await client.put(f"{ROLES_PATH}/{role.id}", params={"name": NEW})

        with pytest.raises(StatementError, match="MissingGreenlet"):
            _ = role.name

    async def test_a_client_without_a_session_takes_no_callbacks(self, role_app: Kwik) -> None:
        """Without a session there is nothing to call them with; the registration says so."""

        async def callback(_session: AsyncSession) -> None:
            pytest.fail("never called")

        async with KwikClient(role_app.app) as unbound:
            assert unbound.kwik_session is None
            with pytest.raises(RuntimeError, match="client fixture"):
                unbound.after_request(callback)


class TestOverlappingRequests:
    """The requests of a test share its connection, so the client refuses one while another is running."""

    async def test_a_second_request_is_refused_while_one_runs(
        self, client: KwikClient, session: KwikAsyncSession, role: Role, regular_user: User
    ) -> None:
        """
        Also from a sibling, from another client of the session and as a user.

        The first one is not disturbed, and those before and after it are sent.
        """
        await client.get(HEALTH_PATH)
        reached = asyncio.Event()
        client.app.state.reached = reached.set
        client.app.state.release = asyncio.Event()
        sibling = client.sibling(client_address=OTHER_ADDRESS)
        other = KwikClient(client.app)
        other._bind(session)
        running = asyncio.create_task(client.put(f"{HELD_PATH}/{role.id}", params={"name": NEW}))
        await reached.wait()

        for send in (
            lambda: client.get(HEALTH_PATH),
            lambda: sibling.get(HEALTH_PATH),
            lambda: other.get(HEALTH_PATH),
            lambda: IdentityAwareTestClient(client).get_as(regular_user, CALLER_PATH),
        ):
            with pytest.raises(pytest.fail.Exception, match=rf"(?s)PUT {HELD_PATH}.*{OVERLAPPING}"):
                await asyncio.wait_for(send(), REFUSED_WITHIN_SECONDS)

        client.app.state.release.set()
        assert (await running).status_code == HTTPStatus.OK
        assert role.name == NEW
        assert (await sibling.get(HEALTH_PATH)).json() == HEALTHY
        assert await count_roles(session, NEW) == ONE_ROLE

    async def test_making_a_token_counts_as_a_request(
        self, client: KwikClient, admin_user: User, regular_user: User
    ) -> None:
        """Two requests as users overlap when the token of the first is still being made."""
        reached, release = asyncio.Event(), asyncio.Event()

        class SlowStore(InMemoryAuthSessionStore):
            async def create(self, session: object) -> None:
                reached.set()
                await release.wait()
                await super().create(session)

        client.app.state.auth_session_store = SlowStore()
        identity_client = IdentityAwareTestClient(client)
        running = asyncio.create_task(identity_client.get_as(admin_user, CALLER_PATH))
        await reached.wait()

        with pytest.raises(pytest.fail.Exception, match=OVERLAPPING):
            await asyncio.wait_for(identity_client.get_as(regular_user, CALLER_PATH), REFUSED_WITHIN_SECONDS)

        release.set()
        assert (await running).status_code == HTTPStatus.OK

    @pytest.mark.parametrize("in_child_task", [False, True])
    async def test_a_request_of_the_application_is_part_of_the_running_one(
        self, client: KwikClient, session: KwikAsyncSession, role: Role, *, in_child_task: bool
    ) -> None:
        """An endpoint and a background task may call the API, also behind a middleware that gives them a task."""
        names: list[str] = []

        async def callback(_session: AsyncSession) -> None:
            names.append(role.name)

        async def act(background: BackgroundTasks) -> None:
            await client.put(f"{ROLES_PATH}/{role.id}", params={"name": NEW})
            background.add_task(client.put, f"{ROLES_PATH}/{role.id}", params={"name": ADDED})

        async def pass_on(request: Request, call_next: RequestResponseEndpoint) -> Response:
            return await call_next(request)

        client.after_request(callback)
        client.app.state.act = act
        if in_child_task:
            client.app.middleware_stack = BaseHTTPMiddleware(client.app.middleware_stack, dispatch=pass_on)
        await client.post(ACT_PATH)

        assert names == [OLD]
        assert role.name == ADDED
        assert await count_roles(session, ADDED) == ONE_ROLE

    async def test_two_requests_inside_one_overlap(self, client: KwikClient) -> None:
        """The first of them is sent, and the second is refused while it runs."""
        results: list[object] = []

        async def act(_background: BackgroundTasks) -> None:
            requests = client.get(ROLES_PATH, params={"name": OLD}), client.get(HEALTH_PATH)
            results.extend(await asyncio.gather(*requests, return_exceptions=True))

        client.app.state.act = act
        await client.post(ACT_PATH)

        first, second = results
        assert isinstance(first, httpx2.Response)
        assert isinstance(second, pytest.fail.Exception)
        assert f"overlaps with GET {ROLES_PATH}" in str(second)

    @pytest.mark.parametrize("in_callback", [False, True])
    async def test_a_task_left_over_from_a_request_is_not_part_of_what_follows(
        self, client: KwikClient, *, in_callback: bool
    ) -> None:
        """What it sends during the callbacks of that request, or during the next one, is refused."""
        release = asyncio.Event()
        left_over: list[asyncio.Task[object]] = []

        async def send_late() -> None:
            await release.wait()
            await client.get(HEALTH_PATH)

        async def leave_a_task(_background: BackgroundTasks) -> None:
            left_over.append(asyncio.create_task(send_late()))

        async def wait_for_the_task(_argument: object) -> None:
            release.set()
            with pytest.raises(pytest.fail.Exception, match=OVERLAPPING):
                await left_over[0]

        client.app.state.act = leave_a_task
        if in_callback:
            client.after_request(wait_for_the_task)
        await client.post(ACT_PATH)
        if not in_callback:
            client.app.state.act = wait_for_the_task
            await client.post(ACT_PATH)

        assert left_over[0].done()

    async def test_a_request_that_outlasts_the_one_around_it_fails_that(self, client: KwikClient, role: Role) -> None:
        """The objects of the test cannot be read again beside it, and would not show what it writes."""
        reached = asyncio.Event()
        client.app.state.reached = reached.set
        client.app.state.release = asyncio.Event()
        left_over: list[asyncio.Task[object]] = []

        async def act(_background: BackgroundTasks) -> None:
            request = client.put(f"{HELD_PATH}/{role.id}", params={"name": NEW})
            left_over.append(asyncio.create_task(request))
            await asyncio.wait_for(reached.wait(), REFUSED_WITHIN_SECONDS)

        client.app.state.act = act
        with pytest.raises(pytest.fail.Exception, match=rf"after POST {ACT_PATH} .*PUT {HELD_PATH}.*{MADE_IN}"):
            await client.post(ACT_PATH)

        client.app.state.release.set()
        await left_over[0]
        await client.get(HEALTH_PATH)
        assert role.name == NEW

    async def test_a_callback_can_send_requests(
        self, client: KwikClient, session: KwikAsyncSession, role: Role, regular_user: User
    ) -> None:
        """They do not call it again, nor check for its changes."""
        statuses: list[int] = []

        async def callback(on: AsyncSession) -> None:
            on.add(Role(name=ADDED, is_active=True, creator_user_id=role.creator_user_id))
            responses = [
                await client.get(HEALTH_PATH),
                await client.sibling(client_address=OTHER_ADDRESS).get(HEALTH_PATH),
                await IdentityAwareTestClient(client).get_as(regular_user, CALLER_PATH),
            ]
            statuses.extend(response.status_code for response in responses)

        client.after_request(callback)
        await client.get(HEALTH_PATH)

        assert statuses == [HTTPStatus.OK] * 3
        assert await count_roles(session, ADDED) == ONE_ROLE

    async def test_a_client_without_a_session_takes_overlapping_requests(self) -> None:
        """Without a shared connection nothing speaks against them."""
        app = FastAPI()
        both = asyncio.Barrier(2)

        @app.get("/both")
        async def wait_for_the_other() -> None:
            await both.wait()

        async with KwikClient(app) as client:
            requests = asyncio.gather(client.get("/both"), client.get("/both"))
            responses = await asyncio.wait_for(requests, REFUSED_WITHIN_SECONDS)

        assert [response.status_code for response in responses] == [HTTPStatus.OK] * 2


@pytest.fixture
def uses(
    session: KwikAsyncSession,
    sibling_session: AbstractAsyncContextManager[KwikAsyncSession],
    task_runner: None,  # noqa: ARG001 - puts the runner's transactions on the connection
) -> list[Callable[[], Awaitable[int]]]:
    """Return what uses the connection of the test: its session, a sibling, and a task."""
    runner = AsyncRunner(pytest.fail)

    async def count_in_sibling() -> int:
        async with sibling_session as sibling:
            return await count_roles(sibling, NEW)

    async def count_in_task() -> int:
        async with runner.transaction() as task_session:
            return await count_roles(task_session, NEW)

    return [lambda: count_roles(session, NEW), count_in_sibling, count_in_task]


class TestTheConnectionDuringARequest:
    """While a request runs, the connection of the test is for the code of that request."""

    @pytest.mark.parametrize("use", range(3))
    async def test_code_outside_the_request_is_refused(
        self, client: KwikClient, role: Role, uses: list[Callable[[], Awaitable[int]]], use: int
    ) -> None:
        """Also when the request is in no transaction; it is not disturbed."""
        reached = asyncio.Event()
        client.app.state.reached = reached.set
        client.app.state.release = asyncio.Event()
        running = asyncio.create_task(client.put(f"{HELD_PATH}/{role.id}", params={"name": NEW}))
        await reached.wait()

        with pytest.raises(pytest.fail.Exception, match=rf"PUT {HELD_PATH}/{role.id} {STILL_RUNNING}"):
            await uses[use]()

        client.app.state.release.set()
        assert (await running).status_code == HTTPStatus.OK
        assert role.name == NEW

    @pytest.mark.parametrize("use", range(3))
    async def test_the_code_of_the_request_is_let_through(
        self, client: KwikClient, role: Role, uses: list[Callable[[], Awaitable[int]]], use: int
    ) -> None:
        """So an application that is given the test's session works, also in the tasks that its endpoints start."""
        counts: list[int] = []

        async def act(_background: BackgroundTasks) -> None:
            await client.put(f"{ROLES_PATH}/{role.id}", params={"name": NEW})
            counts.append(await asyncio.create_task(uses[use]()))

        client.app.state.act = act
        await client.post(ACT_PATH)

        assert counts == [ONE_ROLE]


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

    async def test_it_can_return_the_response_of_an_application_that_failed(
        self, client: KwikClient, session: KwikAsyncSession, role: Role, regular_user: User
    ) -> None:
        """The binding is the client's, which still raises; the address stays when none is given."""
        browser = client.sibling(raise_server_exceptions=False)

        response = await browser.put(f"{CRASH_PATH}/{role.id}", params={"name": NEW})

        assert response.status_code == HTTPStatus.INTERNAL_SERVER_ERROR
        assert role.name == NEW
        with pytest.raises(RuntimeError, match=CRASH):
            await client.put(f"{CRASH_PATH}/{role.id}", params={"name": ADDED})
        elsewhere = browser.sibling(client_address=OTHER_ADDRESS).sibling()
        assert elsewhere.kwik_session is session
        caller = await IdentityAwareTestClient(elsewhere).get_as(regular_user, CALLER_PATH)
        assert caller.json()["peer"] == list(OTHER_ADDRESS)
        response = await elsewhere.put(f"{CRASH_PATH}/{role.id}", params={"name": OLD})
        assert response.status_code == HTTPStatus.INTERNAL_SERVER_ERROR
        with pytest.raises(RuntimeError, match=CRASH):
            await elsewhere.sibling(raise_server_exceptions=True).put(f"{CRASH_PATH}/{role.id}", params={"name": NEW})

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
