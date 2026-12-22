"""
Async HTTP clients that call an ASGI application in process, for tests.

`KwikClient` is the client the ``client`` fixture yields, bound to the test's database session.
`IdentityAwareTestClient` wraps it to send requests as different users:

    from kwik._next.testing import IdentityAwareTestClient

    async def test_reading_as_a_user(client, regular_user, admin_user):
        identity_client = IdentityAwareTestClient(client)

        response = await identity_client.get_as(regular_user, "/protected-endpoint")
        response = await identity_client.get_as(admin_user, "/admin-endpoint")

        # Without a user
        response = await client.get("/public-endpoint")
"""

from __future__ import annotations

import inspect
from contextlib import (
    AbstractAsyncContextManager,
    AbstractContextManager,
    asynccontextmanager,
    contextmanager,
    nullcontext,
)
from typing import TYPE_CHECKING, Any

import anyio
import httpx2
import pytest
from sqlalchemy import inspect as sqlalchemy_inspect
from sqlalchemy.ext.asyncio import AsyncSession

from kwik._next.auth import open_session, store_for
from kwik._next.security import create_token
from kwik._next.testing.refresh import refresh_held_objects
from kwik._next.testing.siblings import (
    RunningRequest,
    current_request,
    fail_inside_a_transaction,
    has_savepoint,
    is_in_application,
    release_savepoints,
    request_in_the_way,
    requests_of,
    siblings_of,
)
from kwik.database import _after_commit_queue_kept, async_session_scope
from kwik.settings import BaseKwikSettings

if TYPE_CHECKING:
    from collections.abc import AsyncGenerator, Awaitable, Callable, Generator

    from starlette.types import ASGIApp

    from kwik._next.auth import AuthSessionStore
    from kwik.models import User

BASE_URL = "http://testserver"
USER_AGENT = "testclient"
CLIENT_ADDRESS = ("testclient", 50000)


class KwikClient(httpx2.AsyncClient):
    """
    An `httpx2.AsyncClient` that sends its requests to an ASGI application, in the same process and event loop.

    The client does not run the application's lifespan; use `LifespanTask` for that. The base URL is
    ``http://testserver``, redirects are followed, and the ``user-agent`` header is ``testclient`` unless given.
    With ``raise_server_exceptions`` set, an exception the application raises propagates out of the request; without
    it, the request returns the 500 response: ``client.sibling(raise_server_exceptions=False)``.

    A test gets its client from a fixture, or from the `sibling` of that one. A client that is made with this class is
    bound to no test: next to ``client`` it leaves the objects of the test as they are, and without it the application
    uses its own sessions, whose commits are real and stay for the next tests.

    The ``client`` fixture binds its client to the test's session, `kwik_session`. The application has sessions of its
    own on the same connection, so a bound client keeps them in step around every request:

    - Before it, the test fails when its session has changes that are not flushed, which the application would not see
      (`fail_on_pending_changes` says what counts), or when a sibling session or a block of ``task_runner`` is in a
      transaction.
    - After it, the callbacks registered with `after_request` run, the session is flushed, and the objects it and its
      open siblings hold are read again (see `kwik._next.testing.refresh.refresh_held_objects`). A session that was in
      no transaction is in none afterwards, and one that had sent no statement in its transaction has no savepoint,
      unless a callback used it. This also happens when the application raises or the request is cancelled. When it
      fails then, the held objects are expired, the first exception comes out, and the other one is a note on it.
    - A second request while one is running fails the test, also from a `sibling`: both would use the one connection.
      So does code outside the request that uses it through the test's session, a sibling session or ``task_runner``.
      A request that is made inside the running one, by an endpoint, a background task or a callback of
      `after_request`, is a part of that, and is sent without these steps, but not inside such a transaction either.
      Two of those cannot overlap, and each must have ended when the request around it ends. One that is still running
      then fails the request around it. One that begins only then, while the held objects are read again, is refused,
      but the request around it succeeds: the test learns of it only if something awaits that task. The same holds for a
      task that the application starts and that uses one of the sessions above.

    A cancellation that hits the application while a statement runs closes the connection. The test's session cannot be
    used after that, and the objects it holds cannot be read. The server may go on with the statement, and keep the
    locks of the test, until it ends.

    The client of ``concurrent_client`` is bound to no session. It takes no such steps, and its requests may overlap.

    Hooks that the test helpers register run around every `send`: each in ``_before_request`` receives the request
    before it is sent, and each in ``_after_response`` receives the response once it arrived. A hook may be a
    function or a coroutine function.
    """

    def __init__(
        self,
        app: ASGIApp,
        *,
        raise_server_exceptions: bool = True,
        client_address: tuple[str, int] = CLIENT_ADDRESS,
        **kwargs: Any,  # noqa: ANN401 - forwarded to `httpx2.AsyncClient`, whose arguments they are
    ) -> None:
        """
        Create a client for `app`.

        Parameters
        ----------
        app : ASGIApp
            The application the requests go to.
        raise_server_exceptions : bool
            Whether an exception the application raises propagates out of the request.
        client_address : tuple[str, int]
            The client address the application sees.
        **kwargs
            Further arguments of `httpx2.AsyncClient`; they override the defaults.

        """
        self._app = app
        self._raise_server_exceptions = raise_server_exceptions
        self._client_address = client_address
        self._arguments = dict(kwargs)
        self._session: AsyncSession | None = None
        # Whether the application is on a database of the test's own, where the helpers may commit too.
        self._commits = False
        self._before_request: list[Callable[[httpx2.Request], object]] = []
        self._after_response: list[Callable[[httpx2.Response], object]] = []
        self._after_request: list[Callable[[AsyncSession], Awaitable[None]]] = []
        kwargs.setdefault("base_url", BASE_URL)
        kwargs.setdefault("follow_redirects", True)
        kwargs.setdefault(
            "transport",
            httpx2.ASGITransport(app=app, client=client_address, raise_app_exceptions=raise_server_exceptions),
        )
        headers = httpx2.Headers({"user-agent": USER_AGENT})
        headers.update(kwargs.pop("headers", None) or {})
        super().__init__(headers=headers, **kwargs)

    @property
    def app(self) -> ASGIApp:
        """The application the requests go to."""
        return self._app

    @property
    def kwik_session(self) -> AsyncSession | None:
        """The test's session the client is bound to, or None for one without it, as that of ``concurrent_client``."""
        return self._session

    def after_request(self, callback: Callable[[AsyncSession], Awaitable[None]]) -> None:
        """
        Call the coroutine function `callback` with the test's session after every request from now on.

        It runs once the application has finished with the request, also when the application raised or the request was
        cancelled, and before the held objects are read again. What it adds to the session is flushed. Requests that it
        makes do not call it again. An application that buffers rows during a request and writes them after it, on a
        connection of its own, can write them here in its tests.

        Raises
        ------
        RuntimeError
            When the client is not bound to a test's session.

        """
        if self._session is None:
            msg = "after_request needs a client that is bound to the test's session, as that of the client fixture is"
            raise RuntimeError(msg)
        self._after_request.append(callback)

    def sibling(
        self, *, client_address: tuple[str, int] | None = None, raise_server_exceptions: bool | None = None
    ) -> KwikClient:
        """
        Return another client of the same application and test, with another address or treatment of exceptions.

        It is made with the arguments this client was made with, except for the ones given here and a ``transport``.
        The session, its checks and the callbacks of `after_request` are shared; headers and cookies set later on
        either client are not.

        Parameters
        ----------
        client_address : tuple[str, int] | None
            The client address the application sees; None for that of this client.
        raise_server_exceptions : bool | None
            Whether an exception the application raises propagates out of the request, and does not become the 500
            response; None for what this client does.

        """
        arguments = {name: value for name, value in self._arguments.items() if name != "transport"}
        sibling = KwikClient(
            self._app,
            raise_server_exceptions=(
                self._raise_server_exceptions if raise_server_exceptions is None else raise_server_exceptions
            ),
            client_address=client_address or self._client_address,
            **arguments,
        )
        sibling._session = self._session
        sibling._commits = self._commits
        sibling._before_request = self._before_request
        sibling._after_response = self._after_response
        sibling._after_request = self._after_request
        return sibling

    def _bind(self, session: AsyncSession) -> None:
        """Keep `session`, the test's, and the application's sessions in step around every request."""
        self._session = session
        self._before_request.append(lambda _request: fail_on_pending_changes(session))
        self._after_response.append(lambda _response: self._synchronize())

    async def _synchronize(self) -> None:
        """
        After a request, run the callbacks, flush what they wrote and read the held objects again.

        Shielded from the AnyIO cancellation that may have ended the request. When it fails, the held objects are
        expired, so that none shows a value from before the request. It counts as a request itself: one that the
        application started and did not await overlaps with it, whether it is running already or begins now.
        """
        session = self._session
        if session is None:
            return
        try:
            description = f"the refresh after {requests_of(session)[0].description}"
            with self._only_request(description, in_application=False), anyio.CancelScope(shield=True):
                for callback in self._after_request:
                    await callback(session)
                for held_by in (session, *siblings_of(session)):
                    await _refresh(held_by)
        except BaseException:
            for held_by in (session, *siblings_of(session)):
                held_by.expire_all()
            raise

    async def _synchronize_after(self, error: BaseException) -> None:
        """Synchronize after the request ended with `error`; a failure becomes a note on it."""
        try:
            await self._synchronize()
        except (Exception, pytest.fail.Exception) as failure:  # noqa: BLE001 - `error` is what the caller raises
            error.add_note(f"after the request the objects that the test holds could not be read again: {failure!r}")

    @contextmanager
    def _only_request(self, description: str, *, in_application: bool | None = None) -> Generator[bool, None, None]:
        """
        Count as a request of the test's session that runs, or fail the test when it would overlap another one.

        It overlaps when one is running, unless the code runs in the innermost of those. Yields whether it does.
        `in_application` says whether the application runs in it; None means that it does when it is the caller.
        """
        if self._session is None:
            yield False
            return
        overlapped = request_in_the_way(self._session)
        if overlapped is not None:
            pytest.fail(
                f"{description} overlaps with {overlapped.description}, which is still running: the requests of a test "
                "share one connection. Await one before the next; one that the application starts has to end before "
                "the one it is made in. Test concurrency with the concurrent_client fixture"
            )
        running = requests_of(self._session)
        request = RunningRequest(description, is_in_application() if in_application is None else in_application)
        running.append(request)
        token = current_request.set(request)
        try:
            yield len(running) > 1
        finally:
            running.remove(request)
            current_request.reset(token)

    async def send(
        self,
        request: httpx2.Request,
        **kwargs: Any,  # noqa: ANN401 - forwarded to `httpx2.AsyncClient.send`, whose arguments they are
    ) -> httpx2.Response:
        """Send `request`, running the hooks before it and after the response."""
        with self._only_request(f"{request.method} {request.url.path}", in_application=True) as inside:
            if inside:
                fail_inside_a_transaction(self._session)
                return await super().send(request, **kwargs)
            for before in self._before_request:
                await _call(before, request)
            try:
                response = await super().send(request, **kwargs)
            except GeneratorExit:
                # The coroutine itself is being closed, and may not await any more.
                raise
            except BaseException as error:
                # There is no response for the hooks, but the application may have written.
                await self._synchronize_after(error)
                raise
            for after in self._after_response:
                await _call(after, response)
            return response


async def _refresh(session: AsyncSession) -> None:
    """Read the objects `session` holds again, and leave its transaction and `after_commit` queue as they were."""
    if has_savepoint(session) or _pending_changes(session):
        await refresh_held_objects(session)
    elif session.in_transaction():
        await refresh_held_objects(session)
        await session.run_sync(release_savepoints)
    else:
        # Not `KwikAsyncSession.begin()`, which would run what a handler of the application queues at this commit.
        with _after_commit_queue_kept(session.sync_session):
            async with AsyncSession.begin(session):
                await refresh_held_objects(session)


async def _call(hook: Callable[[Any], object], argument: object) -> None:
    """Call `hook` with `argument`, and await what it returns when that is awaitable."""
    result = hook(argument)
    if inspect.isawaitable(result):
        await result


def fail_on_pending_changes(session: AsyncSession) -> None:
    """
    Fail the test when a request would miss changes that are not flushed, or be inside another transaction.

    An object that was added, deleted or modified is a change. An assignment of the value an attribute has already is
    none, except where SQLAlchemy cannot tell: on an attribute that is expired or a deferred column that is not
    loaded, and in place on a value the mapping tracks, such as a ``MutableDict``. A change inside a plain JSON value
    is not seen; the refresh after the request overwrites it.

    The transaction of a sibling or of a task's block is a savepoint. What the application commits inside of it would
    be discarded with it.
    """
    fail_inside_a_transaction(session)
    checked = [("the test's session", "await session.flush()", session)]
    checked += [("the sibling session", "commit or roll back the sibling", sibling) for sibling in siblings_of(session)]
    for name, remedy, held_by in checked:
        pending = _pending_changes(held_by)
        if pending:
            lines = "\n".join(f"  {line}" for line in pending)
            pytest.fail(
                f"{name} has changes that are not flushed, which the application does not see: "
                f"{remedy} before the request\n{lines}"
            )


def _pending_changes(session: AsyncSession) -> list[str]:
    """Describe the changes of `session` that are not flushed."""
    pending = [f"added: {_describe(instance)}" for instance in session.new]
    pending += [f"deleted: {_describe(instance)}" for instance in session.deleted]
    pending += [
        f"modified: {_describe(instance)}: {', '.join(_changed_attributes(instance))}"
        for instance in session.dirty
        if session.is_modified(instance)
    ]
    return pending


def _describe(instance: object) -> str:
    """Name a mapped object by its class and primary key, without its own `repr`, which may read unloaded attributes."""
    name = type(instance).__name__
    identity = sqlalchemy_inspect(instance).identity
    return name if identity is None else f"{name} ({', '.join(map(str, identity))})"


def _changed_attributes(instance: object) -> list[str]:
    """Return the names of the attributes of a mapped object whose values changed since they were loaded."""
    return [attribute.key for attribute in sqlalchemy_inspect(instance).attrs if attribute.history.has_changes()]


class IdentityAwareTestClient:
    """
    Enhanced test client with built-in authentication context switching.

    Provides convenient methods for making authenticated requests as different users
    without manually managing authentication tokens or headers. Tokens are minted
    directly from the application settings, so no request is spent on logging in.
    """

    def __init__(
        self,
        client: httpx2.AsyncClient,
        settings: BaseKwikSettings | None = None,
        *,
        auth_session_store: AuthSessionStore | None = None,
    ) -> None:
        """
        Initialize the identity-aware client.

        Args:
            client: Client to wrap, usually the one of the ``client`` fixture
            settings: Settings used to sign tokens; defaults to ``client.app.state.settings``,
                which the application lifespan sets
            auth_session_store: Store in which to open a session per user; defaults to the
                application's own, as ``kwik.auth.store_for`` finds it

        """
        self._client = client
        self._token_cache: dict[int, str] = {}
        self._settings = settings
        self._auth_session_store = auth_session_store

    @property
    def _session(self) -> AsyncSession | None:
        """The test's session the wrapped client is bound to, if any."""
        return getattr(self._client, "kwik_session", None)

    def _app_state_attribute(self, name: str) -> object | None:
        """Return ``client.app.state.<name>``, or None when the wrapped client has no such app state."""
        return getattr(getattr(getattr(self._client, "app", None), "state", None), name, None)

    def _signing_settings(self) -> BaseKwikSettings:
        """Return the settings given to the client, else the application's."""
        settings = self._settings
        if settings is None:
            candidate = self._app_state_attribute("settings")
            settings = candidate if isinstance(candidate, BaseKwikSettings) else None
        if settings is None:
            msg = (
                "IdentityAwareTestClient has no settings to sign tokens with: pass settings, or run the app's lifespan"
            )
            raise RuntimeError(msg)
        return settings

    @asynccontextmanager
    async def _store(self) -> AsyncGenerator[AuthSessionStore | None, None]:
        """
        Yield the store given to the client, else the application's, or None when there is neither.

        One that the application builds on a database session gets the test's, or for the client of
        ``concurrent_client`` a session of its own, which is committed when the block exits.
        """
        if self._auth_session_store is not None:
            yield self._auth_session_store
        elif self._app_state_attribute("auth_session_store") is None and self._session is None:
            if self._app_state_attribute("auth_session_store_factory") is None:
                yield None
            else:
                async with self._committed_session() as session:
                    yield store_for(self._client.app, session)
        else:
            yield store_for(self._client.app, self._session)

    def _committed_session(self) -> AbstractAsyncContextManager[AsyncSession]:
        """Return a session of the application that commits, if the wrapped client is that of ``concurrent_client``."""
        if not getattr(self._client, "_commits", False):
            msg = (
                "the application builds its auth session store on a database session, and the client is bound to "
                "none: wrap the client of the client or the concurrent_client fixture, or pass auth_session_store"
            )
            raise RuntimeError(msg)
        return async_session_scope(session=self._client.app.state.SessionLocal(), commit=True)

    async def token_for(self, user: User) -> str:
        """
        Return a bearer token for ``user``, cached per user id.

        The token is signed with the settings (the ``settings`` argument, else the application's
        ``state.settings``). When there is an auth session store, the one given or the application's,
        the call opens a session in it, so the token passes the per-request session check. A store that
        the application builds on a database session gets the test's, which is then flushed, so the
        application finds the auth session. An endpoint cannot have a new token made with such a store, nor with
        the ``auth_session_store`` argument: that fails the test. With the client of ``concurrent_client`` a store
        on a database session gets a short one that commits, and an endpoint can have a token made too.

        Args:
            user: User to authenticate as

        Returns:
            Access token

        Raises:
            RuntimeError: If there are no settings, or the application's store needs a database
                session and the client is that of neither fixture

        """
        if user.id in self._token_cache:
            return self._token_cache[user.id]

        settings = self._signing_settings()
        async with self._store() as store:
            # The store that the requests of the application share is not built on the test's session. Any other may be.
            is_shared = store is self._app_state_attribute("auth_session_store")
            if not is_shared and self._session is not None and is_in_application():
                pytest.fail(
                    "a new token may be written through the test's session, inside the transaction of the running "
                    "request: make the token with token_for before the request"
                )
            if store is None:
                token = create_token(user_id=user.id, settings=settings).access_token
            else:
                token = (await open_session(user_id=user.id, settings=settings, store=store)).access_token
                if self._session is not None:
                    await self._session.flush()

        self._token_cache[user.id] = token
        return token

    async def _get_auth_token(self, user: User) -> str:
        """Return a bearer token for ``user``; kept for callers of the pre-1.14 private name."""
        return await self.token_for(user)

    def _only_request(self, description: str) -> AbstractContextManager[bool]:
        """Return the wrapped client's guard against overlapping requests; one that is no `KwikClient` has none."""
        if isinstance(self._client, KwikClient):
            return self._client._only_request(description)  # noqa: SLF001 - the two classes belong together
        return nullcontext(enter_result=False)

    async def _make_authenticated_request(
        self,
        method: str,
        user: User,
        url: str,
        **kwargs: Any,  # noqa: ANN401 - forwarded to the method of the client, whose arguments they are
    ) -> httpx2.Response:
        """
        Make an authenticated request as a specific user.

        Args:
            method: HTTP method (GET, POST, etc.)
            user: User to authenticate as
            url: Request URL
            **kwargs: Additional request parameters

        Returns:
            Response object

        """
        with self._only_request(f"{method} {url}") as inside:
            # Checked before the token too: `token_for` flushes, which would hide the test's own changes from the check.
            if self._session is not None and not inside:
                fail_on_pending_changes(self._session)
            token = await self._get_auth_token(user)

        # Add authorization header, merging with any existing headers
        headers = httpx2.Headers(kwargs.pop("headers", None))
        headers["Authorization"] = f"Bearer {token}"

        return await getattr(self._client, method.lower())(url, headers=headers, **kwargs)

    async def get_as(self, user: User, url: str, **kwargs: Any) -> httpx2.Response:  # noqa: ANN401 - as above
        """
        Make authenticated GET request as specific user.

        Args:
            user: User to authenticate as
            url: Request URL
            **kwargs: Additional request parameters

        Returns:
            Response object

        Example:
            response = await client.get_as(admin_user, "/admin/users")

        """
        return await self._make_authenticated_request("GET", user, url, **kwargs)

    async def post_as(self, user: User, url: str, **kwargs: Any) -> httpx2.Response:  # noqa: ANN401 - as above
        """
        Make authenticated POST request as specific user.

        Args:
            user: User to authenticate as
            url: Request URL
            **kwargs: Additional request parameters

        Returns:
            Response object

        Example:
            response = await client.post_as(editor_user, "/posts", json={"title": "New Post"})

        """
        return await self._make_authenticated_request("POST", user, url, **kwargs)

    async def put_as(self, user: User, url: str, **kwargs: Any) -> httpx2.Response:  # noqa: ANN401 - as above
        """
        Make authenticated PUT request as specific user.

        Args:
            user: User to authenticate as
            url: Request URL
            **kwargs: Additional request parameters

        Returns:
            Response object

        """
        return await self._make_authenticated_request("PUT", user, url, **kwargs)

    async def patch_as(self, user: User, url: str, **kwargs: Any) -> httpx2.Response:  # noqa: ANN401 - as above
        """
        Make authenticated PATCH request as specific user.

        Args:
            user: User to authenticate as
            url: Request URL
            **kwargs: Additional request parameters

        Returns:
            Response object

        """
        return await self._make_authenticated_request("PATCH", user, url, **kwargs)

    async def delete_as(self, user: User, url: str, **kwargs: Any) -> httpx2.Response:  # noqa: ANN401 - as above
        """
        Make authenticated DELETE request as specific user.

        Args:
            user: User to authenticate as
            url: Request URL
            **kwargs: Additional request parameters

        Returns:
            Response object

        """
        return await self._make_authenticated_request("DELETE", user, url, **kwargs)

    def clear_token_cache(self) -> None:
        """Clear the authentication token cache."""
        self._token_cache.clear()
