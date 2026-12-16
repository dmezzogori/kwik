"""
A per-worker HTTP client whose requests run on each test's rolled-back session.

Entering a ``TestClient`` runs the application's lifespan, so a client per test repeats
the startup work, and any ``seed_db``, once per test. ``WorkerClient``
enters one ``TestClient`` per application and pytest worker, and ``bind`` hands it to a
single test: the application's ``_get_session`` dependency yields the test's session, and
whatever the test changes on the client or the application is put back when ``bind`` exits.
``WorkerClientRegistry`` keeps one ``WorkerClient`` per application, so directories that
override ``kwik_app`` differently each get a client for their own application.
"""

from __future__ import annotations

import threading
from contextlib import contextmanager
from copy import deepcopy
from dataclasses import dataclass
from typing import TYPE_CHECKING, Self

import pytest
from fastapi.testclient import TestClient

from kwik.api.api import api_router
from kwik.applications import Kwik
from kwik.auth import InMemoryAuthSessionStore
from kwik.dependencies.session import _get_session

if TYPE_CHECKING:
    from collections.abc import Callable, Generator, Iterable
    from types import TracebackType

    from fastapi import FastAPI
    from httpx import URL, Auth, Cookies, Headers, QueryParams, Timeout
    from sqlalchemy.orm import Session

    from kwik.settings import BaseKwikSettings

DEFAULT_ALLOWED_THREAD_PREFIXES = ("AnyIO worker thread", "asyncio_")
"""Threads the async runtime starts on demand and keeps alive between requests."""


def _copy_cookies(cookies: Cookies) -> Cookies:
    copied = type(cookies)()
    for cookie in cookies.jar:
        copied.jar.set_cookie(deepcopy(cookie))
    return copied


@dataclass(frozen=True)
class _ClientConfiguration:
    """The client settings a test may change, captured so they can be put back."""

    base_url: URL
    headers: Headers
    cookies: Cookies
    follow_redirects: bool
    timeout: Timeout
    auth: Auth | None
    event_hooks: dict[str, list[Callable[..., object]]]
    params: QueryParams

    @classmethod
    def capture(cls, client: TestClient) -> Self:
        return cls(
            base_url=client.base_url,
            headers=client.headers.copy(),
            cookies=_copy_cookies(client.cookies),
            follow_redirects=client.follow_redirects,
            timeout=client.timeout,
            auth=deepcopy(client.auth),
            event_hooks={name: list(hooks) for name, hooks in client.event_hooks.items()},
            params=deepcopy(client.params),
        )

    def restore(self, client: TestClient) -> None:
        client.base_url = self.base_url
        client.headers = self.headers.copy()
        client.cookies = _copy_cookies(self.cookies)
        client.follow_redirects = self.follow_redirects
        client.timeout = self.timeout
        client.auth = deepcopy(self.auth)
        client.event_hooks = {name: list(hooks) for name, hooks in self.event_hooks.items()}
        client.params = deepcopy(self.params)


class WorkerClient:
    """
    One ``TestClient`` per pytest worker, bound to each test's session in turn.

    ``with WorkerClient(app, ...)`` enters ``TestClient(app)`` once, so the lifespan runs
    once. ``bind(session)`` yields that client with ``_get_session`` overridden to yield
    ``session``; on exit it restores the client configuration, ``app.state``, the
    dependency overrides and the middleware stack, then fails if the test left a
    dependency override behind or started a thread that is still running.

    Threads whose name starts with one of ``allowed_thread_prefixes`` are not reported:
    they belong to the async runtime, which starts them on demand and keeps them alive.
    """

    def __init__(self, app: FastAPI, *, allowed_thread_prefixes: tuple[str, ...]) -> None:
        """Prepare a client for ``app``; nothing starts until the ``with`` block is entered."""
        self._app = app
        self._allowed_thread_prefixes = allowed_thread_prefixes
        self._client: TestClient | None = None
        self._configuration: _ClientConfiguration | None = None
        self._threads_before_enter: frozenset[threading.Thread] = frozenset()

    def __enter__(self) -> Self:
        """Enter the ``TestClient``, which runs the application's lifespan startup."""
        self._threads_before_enter = frozenset(threading.enumerate())
        client = TestClient(app=self._app)
        client.__enter__()
        self._client = client
        self._configuration = _ClientConfiguration.capture(client)
        return self

    def __exit__(
        self,
        exc_type: type[BaseException] | None,
        exc_value: BaseException | None,
        traceback: TracebackType | None,
    ) -> None:
        """Leave the ``TestClient`` (lifespan shutdown) and fail if a thread it started outlived it."""
        client, self._client, self._configuration = self._client, None, None
        if client is not None:
            client.__exit__(exc_type, exc_value, traceback)
        if exc_type is None:
            unexpected = self._unexpected_threads(self._threads_before_enter)
            if unexpected:
                msg = f"threads started by the application are still running: {unexpected}"
                raise AssertionError(msg)

    @contextmanager
    def bind(self, session: Session) -> Generator[TestClient, None, None]:
        """Yield the client with the application's requests running on ``session``."""
        client, configuration = self._client, self._configuration
        if client is None or configuration is None:
            msg = "WorkerClient.bind() needs the WorkerClient to be entered with a `with` block first"
            raise RuntimeError(msg)

        app = self._app
        configuration.restore(client)
        state = vars(app.state).setdefault("_state", {})
        state_baseline = dict(state)
        overrides_baseline = dict(app.dependency_overrides)
        middleware_stack = app.middleware_stack
        threads_at_bind = frozenset(threading.enumerate())

        def _get_session_override() -> Generator[Session, None, None]:
            yield session

        app.dependency_overrides[_get_session] = _get_session_override
        try:
            yield client
        finally:
            overrides_left = app.dependency_overrides.keys() - overrides_baseline.keys() - {_get_session}
            overrides_removed = (overrides_baseline.keys() | {_get_session}) - app.dependency_overrides.keys()
            state.clear()
            state.update(state_baseline)
            app.dependency_overrides.clear()
            app.dependency_overrides.update(overrides_baseline)
            app.middleware_stack = middleware_stack
            configuration.restore(client)

        if overrides_left:
            msg = f"the test left dependency overrides behind: {sorted(map(repr, overrides_left))}"
            raise AssertionError(msg)
        if overrides_removed:
            msg = f"the test removed dependency overrides: {sorted(map(repr, overrides_removed))}"
            raise AssertionError(msg)
        unexpected = self._unexpected_threads(threads_at_bind)
        if unexpected:
            msg = f"the test started threads that are still running: {unexpected}"
            raise AssertionError(msg)

    def _unexpected_threads(self, baseline: Iterable[threading.Thread]) -> list[str]:
        """Name the running threads that are neither in ``baseline`` nor allowed by prefix."""
        known = frozenset(baseline)
        return [
            thread.name
            for thread in threading.enumerate()
            if thread not in known and not thread.name.startswith(self._allowed_thread_prefixes)
        ]


class WorkerClientRegistry:
    """
    One entered ``WorkerClient`` per application, created on first use and left on exit.

    ``worker_client(app)`` enters the ``WorkerClient`` the first time ``app`` is asked for,
    so the application's lifespan runs when the first test that needs it is set up, after
    that test's database fixtures. On exit the clients are left in the reverse order they
    were entered, and each checks for the threads it leaked.
    """

    def __init__(self, *, allowed_thread_prefixes: tuple[str, ...]) -> None:
        """Prepare an empty registry; its clients allow threads with ``allowed_thread_prefixes``."""
        self._allowed_thread_prefixes = allowed_thread_prefixes
        self._worker_clients: dict[int, WorkerClient] = {}

    def __enter__(self) -> Self:
        """Return the registry; clients are entered on demand by ``worker_client``."""
        return self

    def __exit__(
        self,
        exc_type: type[BaseException] | None,
        exc_value: BaseException | None,
        traceback: TracebackType | None,
    ) -> None:
        """Leave every client, newest first, and raise what their exits raised."""
        worker_clients, self._worker_clients = list(self._worker_clients.values()), {}
        errors: list[Exception] = []
        for worker_client in reversed(worker_clients):
            try:
                worker_client.__exit__(exc_type, exc_value, traceback)
            except Exception as error:  # noqa: BLE001 - every client must be left before reporting
                errors.append(error)
        if len(errors) == 1:
            raise errors[0]
        if errors:
            msg = "leaving the worker clients failed"
            raise ExceptionGroup(msg, errors)

    def worker_client(self, app: FastAPI) -> WorkerClient:
        """Return the entered ``WorkerClient`` for ``app``, entering it the first time."""
        # The WorkerClient keeps ``app`` alive, so its id cannot be reused while it is a key.
        worker_client = self._worker_clients.get(id(app))
        if worker_client is None:
            worker_client = WorkerClient(app, allowed_thread_prefixes=self._allowed_thread_prefixes).__enter__()
            self._worker_clients[id(app)] = worker_client
        return worker_client


@pytest.fixture(scope="session")
def auth_store() -> InMemoryAuthSessionStore:
    """
    Return the auth session store ``kwik_app`` is configured with.

    Only ``kwik_app`` requests it, so a project may override it with a store of any scope
    as long as it overrides ``kwik_app`` too.
    """
    return InMemoryAuthSessionStore()


@pytest.fixture(scope="session")
def kwik_app(settings: BaseKwikSettings, auth_store: InMemoryAuthSessionStore) -> Kwik:
    """Return the application ``client`` sends requests to: kwik's API with auth sessions enabled."""
    return Kwik(settings=settings, api_router=api_router, auth_session_store=auth_store)


@pytest.fixture(scope="session")
def kwik_allowed_thread_prefixes() -> tuple[str, ...]:
    """Return the name prefixes of threads ``client`` may leave running; override to add your own."""
    return DEFAULT_ALLOWED_THREAD_PREFIXES


@pytest.fixture(scope="session")
def _kwik_worker_clients(kwik_allowed_thread_prefixes: tuple[str, ...]) -> Generator[WorkerClientRegistry, None, None]:
    """Hold one ``WorkerClient`` per application for the worker, so each lifespan runs once."""
    with WorkerClientRegistry(allowed_thread_prefixes=kwik_allowed_thread_prefixes) as registry:
        yield registry


@pytest.fixture
def client(
    kwik_app: Kwik, session: Session, _kwik_worker_clients: WorkerClientRegistry
) -> Generator[TestClient, None, None]:
    """
    Yield an HTTP client for ``kwik_app`` whose requests run on the test's ``session``.

    The test and the application share one session, so the test sees the API's writes
    without a commit, and all of them are rolled back with ``session``. Whatever the test
    changes on the client or the application is put back afterwards. The client belongs to
    the ``kwik_app`` this test resolves, so a directory that overrides ``kwik_app`` gets its own.
    """
    with _kwik_worker_clients.worker_client(kwik_app.app).bind(session) as test_client:
        yield test_client
