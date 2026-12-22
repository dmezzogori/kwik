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
from typing import TYPE_CHECKING, Any

import httpx2
import pytest
from sqlalchemy import inspect as sqlalchemy_inspect

from kwik._next.auth import open_session, store_for
from kwik._next.security import create_token
from kwik._next.testing.refresh import refresh_held_objects
from kwik.settings import BaseKwikSettings

if TYPE_CHECKING:
    from collections.abc import Awaitable, Callable

    from sqlalchemy.ext.asyncio import AsyncSession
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
    it, the request returns the 500 response.

    The ``client`` fixture binds its client to the test's session, `kwik_session`. The application has sessions of its
    own, so a bound client keeps the two in step around every request:

    - Before it, the test fails when its session has changes that are not flushed, which the application would not see.
    - After it, also when the application raises, the callbacks registered with `after_request` run, the session is
      flushed, and the objects it holds are read again (see `kwik._next.testing.refresh.refresh_held_objects`).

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
        self._arguments = dict(kwargs)
        self._session: AsyncSession | None = None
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
        """The test's session the client is bound to, or None for a client that no fixture bound."""
        return self._session

    def after_request(self, callback: Callable[[AsyncSession], Awaitable[None]]) -> None:
        """
        Call the coroutine function `callback` with the test's session after every request from now on.

        It runs once the application has finished with the request, also when the application raised, and before the
        held objects are read again. What it adds to the session is flushed. An application that buffers rows during a
        request and writes them after it, on a connection of its own, can write them here in its tests.

        Raises
        ------
        RuntimeError
            When the client is not bound to a test's session.

        """
        if self._session is None:
            msg = "after_request needs a client that is bound to the test's session, as that of the client fixture is"
            raise RuntimeError(msg)
        self._after_request.append(callback)

    def sibling(self, *, client_address: tuple[str, int]) -> KwikClient:
        """
        Return another client of the same application and test, whose requests come from `client_address`.

        It is made with the arguments this client was made with, except for a ``transport``. The session, its checks
        and the callbacks of `after_request` are shared; headers and cookies set later on either client are not.
        """
        arguments = {name: value for name, value in self._arguments.items() if name != "transport"}
        sibling = KwikClient(
            self._app,
            raise_server_exceptions=self._raise_server_exceptions,
            client_address=client_address,
            **arguments,
        )
        sibling._session = self._session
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
        """After a request, run the callbacks, flush what they wrote and read the held objects again."""
        if self._session is None:
            return
        for callback in self._after_request:
            await callback(self._session)
        await refresh_held_objects(self._session)

    async def send(
        self,
        request: httpx2.Request,
        **kwargs: Any,  # noqa: ANN401 - forwarded to `httpx2.AsyncClient.send`, whose arguments they are
    ) -> httpx2.Response:
        """Send `request`, running the hooks before it and after the response."""
        for before in self._before_request:
            await _call(before, request)
        try:
            response = await super().send(request, **kwargs)
        except Exception:
            # The application raised: there is no response for the hooks, but the request may have written.
            await self._synchronize()
            raise
        for after in self._after_response:
            await _call(after, response)
        return response


async def _call(hook: Callable[[Any], object], argument: object) -> None:
    """Call `hook` with `argument`, and await what it returns when that is awaitable."""
    result = hook(argument)
    if inspect.isawaitable(result):
        await result


def fail_on_pending_changes(session: AsyncSession) -> None:
    """
    Fail the test when `session` has changes that are not flushed, naming the objects.

    An assignment that leaves the value as it was is not a change.
    """
    pending = [f"added: {_describe(instance)}" for instance in session.new]
    pending += [f"deleted: {_describe(instance)}" for instance in session.deleted]
    pending += [
        f"modified: {_describe(instance)}: {', '.join(_changed_attributes(instance))}"
        for instance in session.dirty
        if session.is_modified(instance)
    ]
    if pending:
        lines = "\n".join(f"  {line}" for line in pending)
        pytest.fail(
            "the test's session has changes that are not flushed, which the application does not see: "
            f"await session.flush() before the request\n{lines}"
        )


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

    def _store(self) -> AuthSessionStore | None:
        """Return the store given to the client, else the application's, built on the test's session if need be."""
        if self._auth_session_store is not None:
            return self._auth_session_store
        if self._app_state_attribute("auth_session_store") is None:
            if self._app_state_attribute("auth_session_store_factory") is None:
                return None
            if self._session is None:
                msg = (
                    "the application builds its auth session store on a database session, and the client is bound to "
                    "none: wrap the client of the client fixture, or pass auth_session_store"
                )
                raise RuntimeError(msg)
        return store_for(self._client.app, self._session)

    async def token_for(self, user: User) -> str:
        """
        Return a bearer token for ``user``, cached per user id.

        The token is signed with the settings (the ``settings`` argument, else the application's
        ``state.settings``). When there is an auth session store, the one given or the application's,
        the call opens a session in it, so the token passes the per-request session check. A store that
        the application builds on a database session gets the test's, which is then flushed, so the
        application finds the auth session.

        Args:
            user: User to authenticate as

        Returns:
            Access token

        Raises:
            RuntimeError: If there are no settings, or the application's store needs a database
                session and the client is bound to none

        """
        if user.id in self._token_cache:
            return self._token_cache[user.id]

        settings = self._signing_settings()
        store = self._store()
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
        # Checked before the token too: `token_for` flushes, which would hide the test's own changes from the check.
        if self._session is not None:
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
