"""
Tests for Kwik application class and seeding functionality.

The applications are built here and run with `running`, which starts their lifespan on the test's event loop. A test
that lets a seed commit for real writes a marker role and deletes it, because the test database outlives the test.
"""

from __future__ import annotations

import asyncio
import re
import sqlite3
import sys
import threading
import time
from contextlib import asynccontextmanager
from dataclasses import dataclass, field
from functools import partial, wraps
from http import HTTPStatus
from typing import TYPE_CHECKING, Annotated, Any
from unittest.mock import AsyncMock, MagicMock

import anyio
import httpx2
import pytest
from fastapi import APIRouter, Depends, FastAPI, Request, WebSocket
from fastapi.middleware.gzip import GZipMiddleware
from pydantic import SecretStr
from sqlalchemy import create_engine as sqlalchemy_create_engine
from sqlalchemy import delete, event, select, text
from sqlalchemy.exc import IntegrityError, OperationalError
from sqlalchemy.exc import TimeoutError as PoolTimeoutError
from sqlalchemy.ext.asyncio import AsyncEngine, AsyncSession
from sqlalchemy.orm.exc import StaleDataError
from sqlalchemy.pool import AsyncAdaptedQueuePool
from starlette.middleware.cors import CORSMiddleware
from uvicorn.middleware.proxy_headers import ProxyHeadersMiddleware

from kwik._proxy import UnknownProxyMiddleware
from kwik._streams import StreamHintMiddleware
from kwik.api import build_api_router
from kwik.applications import Kwik
from kwik.applications._time_zone import TIME_ZONE_CHECK_CONNECT_TIMEOUT_SECONDS
from kwik.auth import InMemoryAuthSessionStore, open_session, revoke_user_sessions
from kwik.crud import Context, crud_roles, crud_users
from kwik.database import (
    KwikAsyncSession,
    after_commit,
    async_session_scope,
    create_async_session,
    on_engine_created,
)
from kwik.dependencies import (
    ApiKeyContext,
    AuthSessions,
    NoUserContext,
    Session,
    Settings,
    UserContext,
    current_token,
    current_user,
    verify_api_key,
)
from kwik.dependencies.session import _get_session
from kwik.dependencies.settings import _get_settings
from kwik.dependencies.token import _get_auth_session_store, bearer_scheme
from kwik.exceptions import (
    KwikError,
    integrity_error_handler,
    kwik_exception_handler,
    operational_error_handler,
    pool_timeout_handler,
    stale_data_error_handler,
    value_error_handler,
)
from kwik.logging import logger
from kwik.models import Role
from kwik.schemas import RoleDefinition, UserRegistration
from kwik.settings import BaseKwikSettings, redacted_settings_dump
from kwik.testing.client import KwikClient
from kwik.testing.lifespan import LifespanTask
from tests.shared import marker_name
from tests.support import running

if TYPE_CHECKING:
    from collections.abc import AsyncGenerator, Awaitable, Callable, Generator
    from pathlib import Path

    from fastapi import Request
    from sqlalchemy.engine import URL, Connection, Engine

    from kwik.auth import AuthSessionStore
    from kwik.models import User

PING_PATH = "/ping"
DATABASE_PATH = "/database"
TOKEN_PATH = "/token"
REVOKE_PATH = "/revoke"
USER_ID = 1

api_router = APIRouter()


@api_router.get(PING_PATH)
async def ping() -> dict[str, bool]:
    """Answer without using the database."""
    return {"ok": True}


@api_router.get(DATABASE_PATH)
async def read_from_database(session: Session) -> dict[str, int | None]:
    """Answer with what a statement on the request's session returns."""
    return {"value": await session.scalar(text("SELECT 1"))}


@api_router.get(TOKEN_PATH)
async def read_token(token: current_token) -> dict[str, int | None]:
    """Answer with the user of the bearer token, after the auth-session check."""
    return {"sub": token.sub}


@api_router.post(REVOKE_PATH)
async def revoke_sessions(store: AuthSessions) -> dict[str, bool]:
    """Revoke a user's sessions and answer whether they were, as a password reset does."""
    return {"revoked": await revoke_user_sessions(user_id=USER_ID, store=store)}


@dataclass
class EngineLog:
    """The engines kwik created during a test, and the sync engines behind them that were disposed of, in order."""

    created: list[AsyncEngine] = field(default_factory=list)
    disposed: list[Engine] = field(default_factory=list)


@pytest.fixture
def app_engines() -> Generator[EngineLog, None, None]:
    """Record every engine kwik creates from now on, and each disposal of one."""
    log = EngineLog()

    def on_disposed(engine: Engine) -> None:
        log.disposed.append(engine)

    def on_created(engine: Engine | AsyncEngine) -> None:
        assert isinstance(engine, AsyncEngine)
        log.created.append(engine)
        event.listen(engine.sync_engine, "engine_disposed", on_disposed)

    unregister = on_engine_created(on_created)
    try:
        yield log
    finally:
        unregister()


def app_pool(engines: EngineLog) -> AsyncAdaptedQueuePool:
    """Return the connection pool of the application's engine."""
    pool = engines.created[0].pool
    assert isinstance(pool, AsyncAdaptedQueuePool)
    return pool


def assert_disposed_once(engines: EngineLog) -> None:
    """Check that the application created one engine and disposed of it once."""
    assert len(engines.created) == 1
    assert engines.disposed == [engines.created[0].sync_engine]


def assert_state_is_clean(app: FastAPI) -> None:
    """Check that the lifespan left neither the settings nor the session factory on the application's state."""
    assert not hasattr(app.state, "settings")
    assert not hasattr(app.state, "SessionLocal")


async def delete_role(engine: AsyncEngine, name: str) -> None:
    """Delete the marker role a seed committed for real."""
    async with async_session_scope(session=create_async_session(engine), commit=True) as session:
        await session.execute(delete(Role).where(Role.name == name))


class TestKwikApplicationCreation:
    """Test basic Kwik application creation with and without seeding."""

    def test_kwik_creation_without_seed_db(self, settings: BaseKwikSettings) -> None:
        """Test that Kwik can be created without seed_db parameter (default None)."""
        kwik_app = Kwik(settings=settings, api_router=api_router)

        assert kwik_app is not None
        assert kwik_app.settings == settings
        assert kwik_app.app is not None
        assert kwik_app.app.title == settings.PROJECT_NAME

    def test_kwik_creation_with_seed_db(self, settings: BaseKwikSettings) -> None:
        """Test that Kwik can be created with a seed_db callable."""
        mock_seed_db = AsyncMock()

        kwik_app = Kwik(settings=settings, api_router=api_router, seed_db=mock_seed_db)

        assert kwik_app is not None
        assert kwik_app.settings == settings
        assert kwik_app.app is not None

    def test_auth_session_store_on_app_state(self, settings: BaseKwikSettings) -> None:
        """The auth session store passed to Kwik is reachable on the app state before startup."""
        store = InMemoryAuthSessionStore()

        kwik_app = Kwik(settings=settings, api_router=api_router, auth_session_store=store)

        assert kwik_app.app.state.auth_session_store is store

    def test_default_has_no_store(self, settings: BaseKwikSettings) -> None:
        """Without a store the app state holds None, so sessions are not checked."""
        kwik_app = Kwik(settings=settings, api_router=api_router)

        assert kwik_app.app.state.auth_session_store is None

    def test_telemetry_config_reaches_fastapi(self, settings: BaseKwikSettings) -> None:
        """The telemetry configuration passed to Kwik is handed to FastAPI; omitted options keep their defaults."""
        kwik_app = Kwik(settings=settings, api_router=api_router, telemetry={"tracing": False})

        assert kwik_app.app._telemetry["tracing"] is False
        assert kwik_app.app._telemetry["metrics"] is True

    def test_default_telemetry_is_fastapi_default(self, settings: BaseKwikSettings) -> None:
        """Without a telemetry configuration FastAPI's defaults apply."""
        kwik_app = Kwik(settings=settings, api_router=api_router)

        assert kwik_app.app._telemetry["tracing"] is True

    def test_middlewares_and_exception_handlers(self, settings: BaseKwikSettings) -> None:
        """The application has kwik's middlewares, CORS only with configured origins, and its exception handlers."""
        with_origins = BaseKwikSettings.model_validate(
            {**settings.model_dump(), "BACKEND_CORS_ORIGINS": ["http://frontend.test"]},
        )

        app = Kwik(settings=settings, api_router=api_router).app
        cors_app = Kwik(settings=with_origins, api_router=api_router).app

        # The middleware added last comes first.
        assert [middleware.cls for middleware in app.user_middleware] == [
            GZipMiddleware,
            StreamHintMiddleware,
            UnknownProxyMiddleware,
            ProxyHeadersMiddleware,
        ]
        assert [middleware.cls for middleware in cors_app.user_middleware] == [
            CORSMiddleware,
            GZipMiddleware,
            StreamHintMiddleware,
            UnknownProxyMiddleware,
            ProxyHeadersMiddleware,
        ]
        assert cors_app.user_middleware[0].kwargs["allow_origins"] == ("http://frontend.test",)
        assert app.exception_handlers[KwikError] is kwik_exception_handler
        assert app.exception_handlers[ValueError] is value_error_handler
        assert app.exception_handlers[PoolTimeoutError] is pool_timeout_handler
        assert app.exception_handlers[OperationalError] is operational_error_handler
        assert app.exception_handlers[IntegrityError] is integrity_error_handler
        assert app.exception_handlers[StaleDataError] is stale_data_error_handler


@pytest.mark.parametrize(
    ("setting", "peer", "seen"),
    [
        ({}, "127.0.0.1", "203.0.113.7"),
        ({}, "10.0.0.1", "10.0.0.1"),
        ({"FORWARDED_ALLOW_IPS": "10.0.0.1"}, "10.0.0.1", "203.0.113.7"),
        ({"FORWARDED_ALLOW_IPS": "10.0.0.1"}, "127.0.0.1", "127.0.0.1"),
        ({"PROXY_HEADERS": False}, "127.0.0.1", "127.0.0.1"),
    ],
)
async def test_the_address_of_the_client_comes_from_a_trusted_proxy(
    settings: BaseKwikSettings, setting: dict[str, object], peer: str, seen: str
) -> None:
    """The application believes the proxies of the settings, and those of this host without the setting."""
    router = APIRouter()

    @router.get("/client")
    async def client_of(request: Request) -> str:
        return request.client.host

    app = Kwik(settings=BaseKwikSettings.model_validate(settings.model_dump() | setting), api_router=router).app
    transport = httpx2.ASGITransport(app=app, client=(peer, 1234))
    async with running(app), httpx2.AsyncClient(transport=transport, base_url="http://app") as client:
        response = await client.get(f"{settings.API_V1_STR}/client", headers={"X-Forwarded-For": "203.0.113.7"})

    assert response.json() == seen


async def test_the_lifespan_of_a_router_runs_inside_that_of_kwik(settings: BaseKwikSettings) -> None:
    """What an application starts and stops itself has the database, and what the seed has written."""
    ran: list[tuple[str, bool]] = []

    async def seed(session: AsyncSession, _: BaseKwikSettings) -> None:
        ran.append(("seed", session.bind is not None))

    @asynccontextmanager
    async def own(app: FastAPI) -> AsyncGenerator[None, None]:
        ran.append(("start", hasattr(app.state, "SessionLocal")))
        yield
        ran.append(("stop", hasattr(app.state, "SessionLocal")))

    inner, outer = APIRouter(lifespan=own), APIRouter()
    outer.include_router(inner)
    app = Kwik(settings=settings, api_router=outer, seed_db=seed).app

    async with running(app):
        ran.append(("serve", True))

    assert ran == [("seed", True), ("start", True), ("serve", True), ("stop", True)]
    assert not hasattr(app.state, "SessionLocal")


async def async_store_factory(*_: object) -> AuthSessionStore:
    """Return a store, but as a coroutine function."""
    return InMemoryAuthSessionStore()


def generator_store_factory(*_: object) -> Generator[AuthSessionStore, None, None]:
    """Yield a store instead of returning it, as a dependency with a clean-up does."""
    yield InMemoryAuthSessionStore()


async def async_generator_store_factory(*_: object) -> AsyncGenerator[AuthSessionStore, None]:
    """Yield a store instead of returning it, as an async dependency with a clean-up does."""
    yield InMemoryAuthSessionStore()


def forgetful_store_factory(*_: object) -> None:
    """Build a store and forget to return it."""
    InMemoryAuthSessionStore()


# Each factory that kwik refuses, with what the error says that it returns.
ASYNC_FACTORY = (async_store_factory, "a coroutine, as an async def function does")
GENERATOR_FACTORY = (generator_store_factory, "a generator, as a function that yields the store does")
ASYNC_GENERATOR_FACTORY = (
    async_generator_store_factory,
    "an async generator, as an async def function that yields the store does",
)
FORGETFUL_FACTORY = (forgetful_store_factory, "None, as a function without a return statement does")


def factory_refused(factory: Callable[..., object], returned: str) -> str:
    """Return a pattern for the whole error that refuses `factory` for what it returns."""
    message = (
        "auth_session_store_factory must be a plain function that returns the store, "
        f"and {__name__}.{factory.__name__} returns {returned}"
    )
    return f"^{re.escape(message)}$"


class TestAuthSessionStoreConfiguration:
    """The application takes a store or a store factory, and holds both on its state from construction on."""

    def test_store_attributes_are_readable_before_startup(self, settings: BaseKwikSettings) -> None:
        """Both attributes exist before the lifespan runs: what was passed, and None for what was not."""
        store = InMemoryAuthSessionStore()

        def factory(_request: Request | None, _session: AsyncSession, _settings: BaseKwikSettings) -> AuthSessionStore:
            return store

        with_store = Kwik(settings=settings, api_router=api_router, auth_session_store=store).app
        with_factory = Kwik(settings=settings, api_router=api_router, auth_session_store_factory=factory).app
        with_neither = Kwik(settings=settings, api_router=api_router).app

        assert with_store.state.auth_session_store is store
        assert with_store.state.auth_session_store_factory is None
        assert with_factory.state.auth_session_store is None
        assert with_factory.state.auth_session_store_factory is factory
        assert with_neither.state.auth_session_store is None
        assert with_neither.state.auth_session_store_factory is None

    def test_store_and_factory_together_are_rejected(self, settings: BaseKwikSettings) -> None:
        """A store and a factory cannot both be the application's store."""
        store = InMemoryAuthSessionStore()

        with pytest.raises(ValueError, match="auth_session_store or auth_session_store_factory, not both"):
            Kwik(
                settings=settings,
                api_router=api_router,
                auth_session_store=store,
                auth_session_store_factory=lambda _request, _session, _settings: store,
            )

    @pytest.mark.parametrize("after_construction", [False, True], ids=["passed", "assigned-after-construction"])
    async def test_factory_is_used_in_a_request(self, settings: BaseKwikSettings, *, after_construction: bool) -> None:
        """A factory, passed or assigned once the application exists, builds the store that checks a request's token."""
        store = InMemoryAuthSessionStore()
        calls: list[tuple[str | None, AsyncSession, BaseKwikSettings]] = []

        def factory(request: Request | None, session: AsyncSession, settings: BaseKwikSettings) -> AuthSessionStore:
            calls.append((None if request is None else request.url.path, session, settings))
            return store

        if after_construction:
            kwik_app = Kwik(settings=settings, api_router=api_router)
            kwik_app.app.state.auth_session_store_factory = factory
        else:
            kwik_app = Kwik(settings=settings, api_router=api_router, auth_session_store_factory=factory)
        known = await open_session(user_id=USER_ID, settings=settings, store=store)
        unknown = await open_session(user_id=USER_ID, settings=settings, store=InMemoryAuthSessionStore())
        path = f"{settings.API_V1_STR}{TOKEN_PATH}"

        async with running(kwik_app.app), KwikClient(kwik_app.app) as client:
            app_engine = kwik_app.app.state.SessionLocal.kw["bind"]
            accepted = await client.get(path, headers={"Authorization": f"Bearer {known.access_token}"})
            refused = await client.get(path, headers={"Authorization": f"Bearer {unknown.access_token}"})

        assert accepted.status_code == HTTPStatus.OK
        assert accepted.json() == {"sub": USER_ID}
        assert refused.status_code == HTTPStatus.UNAUTHORIZED
        assert [called_path for called_path, _, _ in calls] == [path, path]
        for _, session, passed_settings in calls:
            assert isinstance(session, KwikAsyncSession)
            assert session.bind is app_engine
            assert passed_settings is settings

    @pytest.mark.parametrize("wrap", [lambda factory: factory, partial], ids=["function", "partial"])
    @pytest.mark.parametrize(
        ("factory", "returned"),
        [ASYNC_FACTORY, GENERATOR_FACTORY, ASYNC_GENERATOR_FACTORY],
        ids=["coroutine", "generator", "async-generator"],
    )
    def test_factory_that_cannot_return_a_store_is_rejected_at_construction(
        self, settings: BaseKwikSettings, factory: Callable[..., Any], returned: str, wrap: Callable[..., Any]
    ) -> None:
        """A factory whose kind of function never returns a store is refused before it is called, by name."""
        with pytest.raises(TypeError, match=factory_refused(factory, returned)):
            Kwik(settings=settings, api_router=api_router, auth_session_store_factory=wrap(factory))

    @pytest.mark.parametrize(
        ("factory", "returned"),
        [ASYNC_FACTORY, GENERATOR_FACTORY, ASYNC_GENERATOR_FACTORY, FORGETFUL_FACTORY],
        ids=["coroutine", "generator", "async-generator", "none"],
    )
    async def test_factory_that_returns_no_store_fails_the_request(
        self, settings: BaseKwikSettings, factory: Callable[..., Any], returned: str
    ) -> None:
        """A request with a valid token fails, instead of passing without a check of the token's session."""
        app = Kwik(settings=settings, api_router=api_router).app
        app.state.auth_session_store_factory = factory
        tokens = await open_session(user_id=USER_ID, settings=settings, store=InMemoryAuthSessionStore())
        headers = {"Authorization": f"Bearer {tokens.access_token}"}

        async with running(app), KwikClient(app) as client:
            with pytest.raises(TypeError, match=factory_refused(factory, returned)):
                await client.get(f"{settings.API_V1_STR}{TOKEN_PATH}", headers=headers)

    @pytest.mark.parametrize(
        ("factory", "returned"),
        [ASYNC_FACTORY, GENERATOR_FACTORY, ASYNC_GENERATOR_FACTORY, FORGETFUL_FACTORY],
        ids=["coroutine", "generator", "async-generator", "none"],
    )
    async def test_factory_that_returns_no_store_fails_a_password_reset(
        self, settings: BaseKwikSettings, factory: Callable[..., Any], returned: str
    ) -> None:
        """Revoking a user's sessions raises, instead of answering while the sessions stay active."""
        app = Kwik(settings=settings, api_router=api_router).app
        app.state.auth_session_store_factory = factory

        async with running(app), KwikClient(app) as client:
            with pytest.raises(TypeError, match=factory_refused(factory, returned)):
                await client.post(f"{settings.API_V1_STR}{REVOKE_PATH}")

    async def test_lifespan_leaves_the_store_attributes_alone(self, settings: BaseKwikSettings) -> None:
        """What the attributes hold when the application starts is there while it runs and after it stopped."""
        store = InMemoryAuthSessionStore()

        def factory(_request: Request | None, _session: AsyncSession, _settings: BaseKwikSettings) -> AuthSessionStore:
            return store

        app = Kwik(settings=settings, api_router=api_router).app
        app.state.auth_session_store = store
        app.state.auth_session_store_factory = factory

        async with running(app):
            assert app.state.auth_session_store is store
            assert app.state.auth_session_store_factory is factory

        assert app.state.auth_session_store is store
        assert app.state.auth_session_store_factory is factory


class AsyncSeed:
    """A seed that is an object with an async ``__call__``."""

    def __init__(self) -> None:
        """Record no call yet."""
        self.sessions: list[AsyncSession] = []

    async def __call__(self, session: AsyncSession, _settings: BaseKwikSettings) -> None:
        """Record the session."""
        self.sessions.append(session)


def plain_seed(_session: AsyncSession, _settings: BaseKwikSettings) -> None:
    """Do nothing, synchronously, as a seed written for kwik 1.x."""


async def coroutine_seed(_session: AsyncSession, _settings: BaseKwikSettings) -> None:
    """Do nothing."""


@wraps(coroutine_seed)
def wrapped_seed(session: AsyncSession, settings: BaseKwikSettings) -> Awaitable[None]:
    """Return the coroutine of `coroutine_seed`, as a sync wrapper around a seed does."""
    return coroutine_seed(session, settings)


class TestSeedingFunctionality:
    """Test database seeding functionality during application lifecycle."""

    async def test_seed_db_called_during_startup(self, settings: BaseKwikSettings) -> None:
        """Test that seed_db function is called during application startup."""
        mock_seed_db = AsyncMock()

        kwik_app = Kwik(settings=settings, api_router=api_router, seed_db=mock_seed_db)

        async with running(kwik_app.app):
            mock_seed_db.assert_awaited_once()

        mock_seed_db.assert_awaited_once()

    async def test_seed_db_receives_correct_parameters(self, settings: BaseKwikSettings) -> None:
        """Test that seed_db function receives session and settings as parameters."""
        mock_seed_db = AsyncMock()

        kwik_app = Kwik(settings=settings, api_router=api_router, seed_db=mock_seed_db)

        async with running(kwik_app.app):
            pass

        mock_seed_db.assert_awaited_once()
        call_args = mock_seed_db.call_args

        expected_arg_count = 2
        assert len(call_args[0]) == expected_arg_count
        session, passed_settings = call_args[0]
        assert isinstance(session, KwikAsyncSession)
        assert passed_settings == settings

    async def test_seed_db_called_once_only(self, settings: BaseKwikSettings) -> None:
        """Test that seed_db is called exactly once during application lifecycle."""
        mock_seed_db = AsyncMock()

        kwik_app = Kwik(settings=settings, api_router=api_router, seed_db=mock_seed_db)

        async with running(kwik_app.app), KwikClient(kwik_app.app) as client:
            for _ in range(2):
                assert (await client.get(f"{settings.API_V1_STR}{PING_PATH}")).status_code == HTTPStatus.OK

        mock_seed_db.assert_awaited_once()

    async def test_no_seeding_when_seed_db_is_none(self, settings: BaseKwikSettings) -> None:
        """Test that no seeding occurs when seed_db is None."""
        kwik_app = Kwik(settings=settings, api_router=api_router, seed_db=None)

        async with running(kwik_app.app):
            pass

        assert kwik_app._seed_db is None

    @pytest.mark.parametrize(
        ("seed_db", "name"),
        [
            (plain_seed, f"{__name__}.plain_seed"),
            (wrapped_seed, f"{__name__}.wrapped_seed (a wrapper of {__name__}.coroutine_seed)"),
            (partial(plain_seed), f"{__name__}.plain_seed"),
            (MagicMock(), "unittest.mock.MagicMock"),
        ],
        ids=["function", "wrapper-returning-a-coroutine", "partial", "mock"],
    )
    def test_plain_seed_db_is_rejected_at_construction(
        self, settings: BaseKwikSettings, seed_db: Callable[..., Any], name: str
    ) -> None:
        """A seed that is not a coroutine function is refused, by name, when the application is built."""
        message = f"seed_db must be a coroutine function (async def), and {name} is not"
        with pytest.raises(TypeError, match=re.escape(message)):
            Kwik(settings=settings, api_router=api_router, seed_db=seed_db)

    async def test_async_callables_are_accepted_as_seed_db(self, settings: BaseKwikSettings) -> None:
        """An object with an async ``__call__``, and a partial of one or of a coroutine function, are awaited."""
        seed = AsyncSeed()
        seed_in_partial = AsyncSeed()
        sessions: list[AsyncSession] = []

        async def seed_with_label(label: str, session: AsyncSession, _settings: BaseKwikSettings) -> None:
            assert label == "label"
            sessions.append(session)

        async with (
            running(Kwik(settings=settings, api_router=api_router, seed_db=seed).app),
            running(Kwik(settings=settings, api_router=api_router, seed_db=partial(seed_in_partial)).app),
            running(Kwik(settings=settings, api_router=api_router, seed_db=partial(seed_with_label, "label")).app),
        ):
            assert len(seed.sessions) == 1
            assert len(seed_in_partial.sessions) == 1
            assert len(sessions) == 1


class TestSeedingBehavior:
    """Test seeding behavior with actual database operations."""

    async def test_seed_db_session_functional(
        self, settings: BaseKwikSettings, engine: AsyncEngine, admin_user: User
    ) -> None:
        """Test that the session passed to seed_db can perform database operations; ``admin_user`` needs the schema."""
        name = marker_name()
        created_role_data = None

        async def seed_function(session: AsyncSession, _settings: BaseKwikSettings) -> None:
            nonlocal created_role_data
            context = Context(session=session, user=admin_user)
            role = await crud_roles.create(obj_in=RoleDefinition(name=name, is_active=True), context=context)
            created_role_data = {
                "id": role.id,
                "name": role.name,
                "is_active": role.is_active,
                "creator_user_id": role.creator_user_id,
            }

        kwik_app = Kwik(settings=settings, api_router=api_router, seed_db=seed_function)

        try:
            async with running(kwik_app.app):
                pass
        finally:
            await delete_role(engine, name)

        assert created_role_data is not None
        assert created_role_data["id"] is not None
        assert created_role_data["name"] == name
        assert created_role_data["is_active"] is True
        assert created_role_data["creator_user_id"] == admin_user.id

    async def test_seeded_data_persists(
        self, settings: BaseKwikSettings, engine: AsyncEngine, admin_user: User
    ) -> None:
        """Test that data created by seed function persists after application startup."""
        name = marker_name()

        async def seed_function(session: AsyncSession, _settings: BaseKwikSettings) -> None:
            context = Context(session=session, user=admin_user)
            await crud_roles.create(obj_in=RoleDefinition(name=name, is_active=False), context=context)

        kwik_app = Kwik(settings=settings, api_router=api_router, seed_db=seed_function)

        try:
            async with running(kwik_app.app):
                pass

            async with async_session_scope(session=create_async_session(engine)) as scoped_session:
                context = Context(session=scoped_session, user=admin_user)
                role = await crud_roles.get_by_name(name=name, context=context)

                assert role is not None
                assert role.name == name
                assert role.is_active is False
                assert role.creator_user_id == admin_user.id
        finally:
            await delete_role(engine, name)

    async def test_seed_runs_its_after_commit_callbacks_once_committed(
        self, settings: BaseKwikSettings, engine: AsyncEngine, admin_user: User
    ) -> None:
        """A callback the seed registers with ``after_commit`` runs during the start-up, after the seed's commit."""
        name = marker_name()
        committed: list[bool] = []

        async def look_for_the_role() -> None:
            async with create_async_session(engine) as other:
                committed.append(await other.scalar(select(Role).where(Role.name == name)) is not None)

        async def seed_function(session: AsyncSession, _settings: BaseKwikSettings) -> None:
            session.add(Role(name=name, is_active=True, creator_user_id=admin_user.id))
            after_commit(session, look_for_the_role)

        try:
            async with running(Kwik(settings=settings, api_router=api_router, seed_db=seed_function).app):
                assert committed == [True]
        finally:
            await delete_role(engine, name)


class TestSeedingErrorHandling:
    """Test error handling in seeding functionality."""

    async def test_seed_db_error_handling(self, settings: BaseKwikSettings) -> None:
        """Test that errors in seed function don't crash the application."""

        async def failing_seed_function(_session: AsyncSession, _settings: BaseKwikSettings) -> None:
            error_message = "Intentional seeding error"
            raise ValueError(error_message)

        kwik_app = Kwik(settings=settings, api_router=api_router, seed_db=failing_seed_function)

        with pytest.raises(ValueError, match="Intentional seeding error"):
            await LifespanTask(kwik_app.app).start()

    async def test_seed_db_transaction_rollback(
        self,
        settings: BaseKwikSettings,
        engine: AsyncEngine,
        kwik_schema: None,  # noqa: ARG002 - the tables
    ) -> None:
        """Test that database changes are rolled back when seed function fails."""
        test_email = "rollback@example.com"
        created_ids: list[int] = []

        async def failing_seed_function(session: AsyncSession, _settings: BaseKwikSettings) -> None:
            context = Context(session=session, user=None)
            user = await crud_users.create(
                obj_in=UserRegistration(
                    name="Rollback",
                    surname="User",
                    email=test_email,
                    password="rollbackpassword123",
                ),
                context=context,
            )
            created_ids.append(user.id)
            error_message = "Intentional failure after user creation"
            raise RuntimeError(error_message)

        kwik_app = Kwik(settings=settings, api_router=api_router, seed_db=failing_seed_function)

        with pytest.raises(RuntimeError, match="Intentional failure after user creation"):
            await LifespanTask(kwik_app.app).start()

        assert len(created_ids) == 1
        async with async_session_scope(session=create_async_session(engine)) as scoped_session:
            context = Context(session=scoped_session, user=None)
            user = await crud_users.get_by_email(email=test_email, context=context)

            assert user is None


REDACTED = "**********"
KNOWN_SECRET_KEY = "known-secret-key-value"
KNOWN_DB_PASSWORD = "known-db-password-value"
KNOWN_SUPERUSER_PASSWORD = "known-superuser-password-value"


class TestStartupLogRedaction:
    """The startup debug log must never contain secret settings values."""

    async def test_startup_log_never_contains_secrets(self, settings: BaseKwikSettings) -> None:
        """No secret appears in the debug log, and the redaction marker does."""
        secret_settings = BaseKwikSettings.model_validate(
            {
                **settings.model_dump(),
                "SQLALCHEMY_DATABASE_URI": "",
                "SECRET_KEY": KNOWN_SECRET_KEY,
                "POSTGRES_PASSWORD": KNOWN_DB_PASSWORD,
                "FIRST_SUPERUSER_PASSWORD": KNOWN_SUPERUSER_PASSWORD,
            },
        )
        assert f":{KNOWN_DB_PASSWORD}@" in secret_settings.SQLALCHEMY_DATABASE_URI
        records: list[str] = []
        sink_id = logger.add(records.append, level="DEBUG", format="{message}")
        try:
            async with running(Kwik(settings=secret_settings, api_router=api_router).app):
                pass
        finally:
            logger.remove(sink_id)

        log = "\n".join(records)
        assert REDACTED in log
        for secret in (KNOWN_SECRET_KEY, KNOWN_DB_PASSWORD, KNOWN_SUPERUSER_PASSWORD):
            assert secret not in log
        assert f":{KNOWN_DB_PASSWORD}@" not in log

    def test_database_uri_password_is_redacted(self) -> None:
        """A password embedded in a URL is replaced, the rest of the URL stays."""
        uri_settings = BaseKwikSettings(POSTGRES_PASSWORD=KNOWN_DB_PASSWORD, POSTGRES_SERVER="db")
        dump = redacted_settings_dump(uri_settings)

        assert dump["SQLALCHEMY_DATABASE_URI"] == f"postgresql+psycopg://postgres:{REDACTED}@db:5432/db"

    def test_redaction_keeps_non_secret_values(self, settings: BaseKwikSettings) -> None:
        """Numbers, booleans and ordinary strings are left readable."""
        dump = redacted_settings_dump(settings)

        assert dump["ACCESS_TOKEN_EXPIRE_MINUTES"] == settings.ACCESS_TOKEN_EXPIRE_MINUTES
        assert dump["POSTGRES_SERVER"] == settings.POSTGRES_SERVER

    def test_redaction_covers_a_subclass_field(self) -> None:
        """Fields added by an application subclass follow the same name rule."""

        class AppSettings(BaseKwikSettings):
            MY_API_TOKEN: str = "subclass-token-value"
            SENTRY_DSN: str = "https://key@sentry.example/1"
            SAFE_NAME: str = "visible"

        dump = redacted_settings_dump(AppSettings())

        assert dump["MY_API_TOKEN"] == REDACTED
        assert dump["SENTRY_DSN"] == REDACTED
        assert dump["SAFE_NAME"] == "visible"

    def test_redaction_covers_secret_str_values(self) -> None:
        """SecretStr fields are redacted whatever their name."""

        class AppSettings(BaseKwikSettings):
            OPAQUE: SecretStr = SecretStr("hidden-value")

        assert redacted_settings_dump(AppSettings())["OPAQUE"] == REDACTED


class TestLifespanSettingsDump:
    """The startup settings dump is built only when debug logging is enabled."""

    async def test_settings_dump_not_built_below_debug(
        self, settings: BaseKwikSettings, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        """With the default INFO handler, the settings dump is never formatted."""
        pformat_mock = MagicMock()
        monkeypatch.setattr("kwik.applications.kwik.pformat", pformat_mock)

        async with running(Kwik(settings=settings, api_router=api_router).app):
            pass

        pformat_mock.assert_not_called()

    async def test_settings_dump_logged_at_debug(self, settings: BaseKwikSettings) -> None:
        """At DEBUG the settings dump is logged once at startup."""
        messages: list[str] = []
        handler_id = logger.add(messages.append, level="DEBUG", format="{message}")
        try:
            async with running(Kwik(settings=settings, api_router=api_router).app):
                pass
        finally:
            logger.remove(handler_id)

        dumps = [message for message in messages if "Initializing Kwik application with settings" in message]
        assert len(dumps) == 1


TIME_ZONE_WARNING = "Database time zone is"
UNREACHABLE_PORT = "1"
UNKNOWN_OPTION = "unknown_option=1"
SHORT_BOUND_SECONDS = 0.05
SLOW_CHECK_SECONDS = 1.0
NON_UTC_TIME_ZONE = "Europe/Rome"


def unreachable_database(settings: BaseKwikSettings) -> BaseKwikSettings:
    """Return `settings` for a port on which no database answers, with a known password."""
    return BaseKwikSettings.model_validate(
        {
            **settings.model_dump(),
            "SQLALCHEMY_DATABASE_URI": "",
            "POSTGRES_PORT": UNREACHABLE_PORT,
            "POSTGRES_PASSWORD": KNOWN_DB_PASSWORD,
        },
    )


class TestDatabaseTimeZoneCheck:
    """The lifespan warns when the database time zone is not UTC, and never fails because of the check."""

    async def test_lifespan_is_quiet_for_a_utc_database(
        self, settings: BaseKwikSettings, loguru_messages: list[str], monkeypatch: pytest.MonkeyPatch
    ) -> None:
        """A UTC database produces no time zone warning."""
        monkeypatch.setenv("PGTZ", "UTC")

        async with running(Kwik(settings=settings, api_router=api_router).app):
            pass

        assert not [message for message in loguru_messages if TIME_ZONE_WARNING in message]

    async def test_lifespan_warns_on_non_utc_database(
        self, settings: BaseKwikSettings, loguru_messages: list[str], monkeypatch: pytest.MonkeyPatch
    ) -> None:
        """A database session in another time zone logs one warning that names the time zone."""
        monkeypatch.setenv("PGTZ", NON_UTC_TIME_ZONE)

        async with running(Kwik(settings=settings, api_router=api_router).app):
            pass

        warnings = [message for message in loguru_messages if TIME_ZONE_WARNING in message]
        assert len(warnings) == 1
        assert NON_UTC_TIME_ZONE in warnings[0]

    async def test_lifespan_warns_when_the_tables_cannot_be_read(
        self, settings: BaseKwikSettings, loguru_messages: list[str], monkeypatch: pytest.MonkeyPatch
    ) -> None:
        """The warning about the time zone comes before the tables of kwik are looked at, and start-up continues."""

        def failing_read(_connection: Connection) -> list[str]:
            assert [message for message in loguru_messages if TIME_ZONE_WARNING in message]
            message = "no right to read the catalog"
            raise RuntimeError(message)

        monkeypatch.setenv("PGTZ", NON_UTC_TIME_ZONE)
        monkeypatch.setattr("kwik.applications._time_zone._read_missing_names", failing_read)

        async with running(Kwik(settings=settings, api_router=api_router).app):
            pass

        warnings = [message for message in loguru_messages if TIME_ZONE_WARNING in message]
        assert len(warnings) == 1
        assert "no right to read the catalog" in "\n".join(loguru_messages)

    async def test_check_works_with_an_async_only_driver_name(
        self, settings: BaseKwikSettings, loguru_messages: list[str], monkeypatch: pytest.MonkeyPatch
    ) -> None:
        """A database URL whose driver name exists only for async engines is checked too, over the same database."""
        monkeypatch.setenv("PGTZ", NON_UTC_TIME_ZONE)
        async_only = BaseKwikSettings.model_validate(
            {
                **settings.model_dump(),
                "SQLALCHEMY_DATABASE_URI": settings.SQLALCHEMY_DATABASE_URI.replace("+psycopg:", "+psycopg_async:"),
            },
        )
        assert "+psycopg_async:" in async_only.SQLALCHEMY_DATABASE_URI

        async with running(Kwik(settings=async_only, api_router=api_router).app):
            pass

        warnings = [message for message in loguru_messages if TIME_ZONE_WARNING in message]
        assert len(warnings) == 1
        assert NON_UTC_TIME_ZONE in warnings[0]

    async def test_check_opens_no_connection_of_the_application_pool(
        self, settings: BaseKwikSettings, app_engines: EngineLog
    ) -> None:
        """After a start-up without a seed the application's pool has not connected; the first request connects it."""
        connections: list[object] = []

        def on_connect(connection: object, _record: object) -> None:
            connections.append(connection)

        kwik_app = Kwik(settings=settings, api_router=api_router)

        async with running(kwik_app.app), KwikClient(kwik_app.app) as client:
            pool = app_pool(app_engines)
            assert pool.checkedin() == 0
            assert pool.checkedout() == 0
            event.listen(app_engines.created[0].sync_engine, "connect", on_connect)
            assert (await client.get(f"{settings.API_V1_STR}{DATABASE_PATH}")).json() == {"value": 1}
            assert len(connections) == 1

    async def test_lifespan_continues_when_database_unreachable(
        self, settings: BaseKwikSettings, loguru_messages: list[str]
    ) -> None:
        """An unreachable database does not stop start-up: the check is logged at debug level only, without secrets."""
        async with running(Kwik(settings=unreachable_database(settings), api_router=api_router).app):
            pass

        log = "\n".join(loguru_messages)
        assert TIME_ZONE_WARNING not in log
        assert "Could not read the database time zone" in log
        assert KNOWN_DB_PASSWORD not in log

    async def test_unreachable_database_fails_only_the_requests_that_use_it(self, settings: BaseKwikSettings) -> None:
        """An application whose database is unreachable starts and answers the requests that send no statement."""
        kwik_app = Kwik(settings=unreachable_database(settings), api_router=api_router)

        async with running(kwik_app.app), KwikClient(kwik_app.app, raise_server_exceptions=False) as client:
            without_database = await client.get(f"{settings.API_V1_STR}{PING_PATH}")
            with_database = await client.get(f"{settings.API_V1_STR}{DATABASE_PATH}")

        assert without_database.status_code == HTTPStatus.OK
        assert with_database.status_code == HTTPStatus.SERVICE_UNAVAILABLE

    async def test_lifespan_continues_on_a_programming_error(
        self, settings: BaseKwikSettings, loguru_messages: list[str], app_engines: EngineLog
    ) -> None:
        """A connection error other than `OperationalError` (an unknown URL option) does not stop start-up either."""
        invalid = BaseKwikSettings.model_validate(
            {
                **settings.model_dump(),
                "SQLALCHEMY_DATABASE_URI": f"{settings.SQLALCHEMY_DATABASE_URI}?{UNKNOWN_OPTION}",
            },
        )

        async with running(Kwik(settings=invalid, api_router=api_router).app):
            assert app_engines.disposed == []

        log = "\n".join(loguru_messages)
        assert "Could not read the database time zone" in log
        assert TIME_ZONE_WARNING not in log
        assert_disposed_once(app_engines)

    async def test_lifespan_continues_when_the_check_times_out(
        self, settings: BaseKwikSettings, loguru_messages: list[str], monkeypatch: pytest.MonkeyPatch
    ) -> None:
        """A check that does not answer within its bound is abandoned, logged at debug level, and start-up continues."""
        monkeypatch.setattr("kwik.applications._time_zone.TIME_ZONE_CHECK_TIMEOUT_SECONDS", SHORT_BOUND_SECONDS)
        monkeypatch.setattr(
            "kwik.applications._time_zone._read_database_time_zone",
            lambda _connection: time.sleep(SLOW_CHECK_SECONDS),
        )
        started = time.monotonic()

        async with running(Kwik(settings=settings, api_router=api_router).app):
            elapsed = time.monotonic() - started

        assert elapsed < SLOW_CHECK_SECONDS
        assert "did not answer within" in "\n".join(loguru_messages)

    async def test_check_does_not_block_the_event_loop(
        self, settings: BaseKwikSettings, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        """The check runs in a worker thread, not on the event loop that runs the lifespan."""
        threads: list[int] = []
        loop_thread = threading.get_ident()

        def recording_read(_connection: Connection) -> str:
            threads.append(threading.get_ident())
            return "UTC"

        monkeypatch.setattr("kwik.applications._time_zone._read_database_time_zone", recording_read)

        async with running(Kwik(settings=settings, api_router=api_router).app):
            pass

        assert threads
        assert loop_thread not in threads

    async def test_lifespan_continues_on_a_sqlite_database(
        self,
        settings: BaseKwikSettings,
        loguru_messages: list[str],
        monkeypatch: pytest.MonkeyPatch,
        tmp_path: Path,
    ) -> None:
        """A database that is not PostgreSQL has no `SHOW timezone` and no `connect_timeout`: the check is skipped."""
        # The async driver for SQLite is not a dependency. Nothing connects, so the standard module, which has the
        # attributes SQLAlchemy reads when it creates the engine, stands in for it.
        monkeypatch.setitem(sys.modules, "aiosqlite", sqlite3)
        sqlite = BaseKwikSettings.model_validate(
            {**settings.model_dump(), "SQLALCHEMY_DATABASE_URI": f"sqlite+aiosqlite:///{tmp_path / 'kwik.db'}"},
        )

        async with running(Kwik(settings=sqlite, api_router=api_router).app):
            pass

        log = "\n".join(loguru_messages)
        assert TIME_ZONE_WARNING not in log
        assert "database time zone" not in log

    @pytest.mark.parametrize(
        "error",
        [
            OperationalError("statement", {}, Exception("")),
            OperationalError("statement", {}, Exception("first line\nsecond line")),
            RuntimeError("not a database error"),
            RuntimeError(""),
        ],
        ids=["empty-message", "multi-line", "other-exception", "other-empty"],
    )
    async def test_lifespan_continues_on_any_error_from_the_check(
        self,
        settings: BaseKwikSettings,
        loguru_messages: list[str],
        monkeypatch: pytest.MonkeyPatch,
        error: Exception,
    ) -> None:
        """Whatever the check raises, including an error with an empty message, it is logged at debug and ignored."""

        def failing_read(_connection: Connection) -> str:
            raise error

        monkeypatch.setattr("kwik.applications._time_zone._read_database_time_zone", failing_read)

        async with running(Kwik(settings=settings, api_router=api_router).app):
            pass

        log = "\n".join(loguru_messages)
        assert "Could not read the database time zone" in log
        assert "second line" not in log

    async def test_check_connection_is_bounded(
        self, settings: BaseKwikSettings, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        """The check's connection gives up connecting, and its statement gives up running, after a few seconds."""
        recorded: list[dict[str, Any]] = []

        def recording_create_engine(url: URL, **kwargs: object) -> Engine:
            recorded.append(dict(kwargs))
            return sqlalchemy_create_engine(url, **kwargs)

        monkeypatch.setattr("kwik.applications._time_zone.sqlalchemy_create_engine", recording_create_engine)

        async with running(Kwik(settings=settings, api_router=api_router).app):
            pass

        connect_args = recorded[0]["connect_args"]
        assert connect_args["connect_timeout"] == TIME_ZONE_CHECK_CONNECT_TIMEOUT_SECONDS
        assert "statement_timeout" in connect_args["options"]

    async def test_setup_failure_disposes_the_engine(self, settings: BaseKwikSettings, app_engines: EngineLog) -> None:
        """When seeding raises, the error propagates and the engine is disposed of."""

        async def failing_seed(_session: AsyncSession, _settings: BaseKwikSettings) -> None:
            message = "seeding failed for the test"
            raise ValueError(message)

        app = Kwik(settings=settings, api_router=api_router, seed_db=failing_seed).app

        with pytest.raises(ValueError, match="seeding failed for the test"):
            await LifespanTask(app).start()

        assert_disposed_once(app_engines)
        assert_state_is_clean(app)


TOO_FEW_CONNECTIONS = 1


class TestLifespanEngine:
    """The lifespan creates one async engine, puts its session factory on the state, and always disposes of it."""

    async def test_on_engine_created_sees_the_application_engine(
        self, settings: BaseKwikSettings, app_engines: EngineLog
    ) -> None:
        """A registered callback gets the application's engine, and only that one, before a session exists."""
        kwik_app = Kwik(settings=settings, api_router=api_router)
        assert app_engines.created == []

        async with running(kwik_app.app):
            assert len(app_engines.created) == 1
            factory = kwik_app.app.state.SessionLocal
            assert factory.kw["bind"] is app_engines.created[0]
            async with factory() as session:
                assert isinstance(session, KwikAsyncSession)
            assert app_engines.disposed == []

        assert_disposed_once(app_engines)

    async def test_startup_warns_when_the_pools_can_exceed_the_connection_limit(
        self, settings: BaseKwikSettings, loguru_messages: list[str]
    ) -> None:
        """The start-up compares the pool settings with the database's connection limit, and warns once."""
        limited = settings.model_copy(update={"POSTGRES_MAX_CONNECTIONS": TOO_FEW_CONNECTIONS})

        async with running(Kwik(settings=limited, api_router=api_router).app):
            pass

        warning = f"exceeds POSTGRES_MAX_CONNECTIONS={TOO_FEW_CONNECTIONS}"
        assert len([message for message in loguru_messages if warning in message]) == 1

    @pytest.mark.parametrize(
        ("environment", "is_secure", "lines"),
        [("production", False, 1), ("production", True, 0), ("development", False, 0)],
    )
    async def test_startup_warns_when_cookies_go_over_http(
        self,
        settings: BaseKwikSettings,
        loguru_messages: list[str],
        environment: str,
        is_secure: bool,  # noqa: FBT001 - a parameter of the table
        lines: int,
    ) -> None:
        """In production only: a browser may need it for the development without https."""
        changed = settings.model_copy(update={"APP_ENV": environment, "COOKIE_SECURE": is_secure})

        async with running(Kwik(settings=changed, api_router=api_router).app):
            pass

        assert len([message for message in loguru_messages if "KWIK_COOKIE_SECURE" in message]) == lines

    async def test_state_is_set_for_the_seed_and_removed_at_shutdown(self, settings: BaseKwikSettings) -> None:
        """The settings and the session factory are on the state when the seed runs, and gone after the shutdown."""
        seen: list[tuple[object, object]] = []

        async def seed_function(session: AsyncSession, _settings: BaseKwikSettings) -> None:
            seen.append((app.state.settings, app.state.SessionLocal.kw["bind"]))
            assert session.bind is app.state.SessionLocal.kw["bind"]

        app = Kwik(settings=settings, api_router=api_router, seed_db=seed_function).app
        assert_state_is_clean(app)

        async with running(app):
            assert app.state.settings is settings
            assert seen == [(settings, app.state.SessionLocal.kw["bind"])]

        assert_state_is_clean(app)

    async def test_shutdown_disposes_when_the_session_factory_is_gone(
        self, settings: BaseKwikSettings, app_engines: EngineLog
    ) -> None:
        """Code that removed the session factory from the state does not keep the engine from being disposed of."""
        app = Kwik(settings=settings, api_router=api_router).app

        async with running(app):
            del app.state.SessionLocal

        assert_disposed_once(app_engines)
        assert_state_is_clean(app)

    async def test_unreachable_database_fails_the_seed(
        self, settings: BaseKwikSettings, app_engines: EngineLog
    ) -> None:
        """With an unreachable database a seed that uses it stops the start-up with the connection error."""

        async def seed_function(session: AsyncSession, _settings: BaseKwikSettings) -> None:
            await session.execute(text("SELECT 1"))

        app = Kwik(settings=unreachable_database(settings), api_router=api_router, seed_db=seed_function).app

        with pytest.raises(OperationalError):
            await LifespanTask(app).start()

        assert_disposed_once(app_engines)
        assert_state_is_clean(app)

    async def test_cancelling_the_seed_disposes_the_engine(
        self, settings: BaseKwikSettings, app_engines: EngineLog
    ) -> None:
        """A native cancellation while the seed holds a connection propagates, and the engine is disposed of."""
        seeding = asyncio.Event()

        async def endless_seed(session: AsyncSession, _settings: BaseKwikSettings) -> None:
            await session.execute(text("SELECT 1"))
            seeding.set()
            await asyncio.Event().wait()

        app = Kwik(settings=settings, api_router=api_router, seed_db=endless_seed).app
        starting = asyncio.create_task(LifespanTask(app).start())
        await seeding.wait()
        pool = app_pool(app_engines)
        assert pool.checkedout() == 1
        starting.cancel()

        with pytest.raises(asyncio.CancelledError):
            await starting

        assert pool.checkedout() == 0
        assert_disposed_once(app_engines)
        assert_state_is_clean(app)

    async def test_cancelling_the_time_zone_check_disposes_the_engine(
        self, settings: BaseKwikSettings, app_engines: EngineLog, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        """A native cancellation during the check does not wait for its thread, and the engine is disposed of."""
        loop = asyncio.get_running_loop()
        checking = asyncio.Event()
        release = threading.Event()

        def blocked_read(_connection: Connection) -> str:
            loop.call_soon_threadsafe(checking.set)
            release.wait()
            return "UTC"

        monkeypatch.setattr("kwik.applications._time_zone._read_database_time_zone", blocked_read)
        app = Kwik(settings=settings, api_router=api_router).app
        try:
            starting = asyncio.create_task(LifespanTask(app).start())
            await checking.wait()
            starting.cancel()

            with pytest.raises(asyncio.CancelledError):
                await starting
        finally:
            release.set()

        assert_disposed_once(app_engines)
        assert_state_is_clean(app)

    async def test_cancelling_the_running_application_disposes_the_engine(
        self, settings: BaseKwikSettings, app_engines: EngineLog
    ) -> None:
        """A native cancellation of the task that holds the lifespan closes the pooled connections."""
        app = Kwik(settings=settings, api_router=api_router).app
        started = asyncio.Event()

        async def hold() -> None:
            async with app.router.lifespan_context(app):
                async with app.state.SessionLocal() as session:
                    await session.execute(text("SELECT 1"))
                started.set()
                await asyncio.Event().wait()

        holding = asyncio.create_task(hold())
        await started.wait()
        pool = app_pool(app_engines)
        assert pool.checkedin() == 1
        holding.cancel()

        with pytest.raises(asyncio.CancelledError):
            await holding

        assert pool.checkedin() == 0
        assert_disposed_once(app_engines)
        assert_state_is_clean(app)

    async def test_cancel_scope_does_not_interrupt_the_disposal(
        self, settings: BaseKwikSettings, app_engines: EngineLog, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        """In a cancelled AnyIO scope, where every wait is cancelled anew, a disposal that waits still completes."""
        dispose = AsyncEngine.dispose

        async def waiting_dispose(engine: AsyncEngine, *, close: bool = True) -> None:
            await asyncio.sleep(0)
            await dispose(engine, close=close)

        monkeypatch.setattr(AsyncEngine, "dispose", waiting_dispose)
        app = Kwik(settings=settings, api_router=api_router).app

        with anyio.CancelScope() as scope:
            async with app.router.lifespan_context(app):
                scope.cancel()
                await anyio.sleep_forever()

        assert scope.cancelled_caught
        assert_disposed_once(app_engines)
        assert_state_is_clean(app)


OVERRIDES_WARNING = "rebuilds every request's dependency graph"
LIFETIME_WARNING = "The access tokens of auth sessions live"
SHORT_MINUTES = 5
PRODUCTION_SECRET_KEY = "a-production-secret-key-of-at-least-32-bytes"


def production(settings: BaseKwikSettings) -> BaseKwikSettings:
    """Return `settings` for the production environment."""
    return BaseKwikSettings.model_validate(
        {**settings.model_dump(), "APP_ENV": "production", "SECRET_KEY": PRODUCTION_SECRET_KEY},
    )


def guard(session: Session) -> None:
    """Refuse nobody: the result of a statement that is not awaited is true."""


def scoped(session: Session) -> Generator[AsyncSession, None, None]:
    """Give the session in a generator."""
    yield session


class SyncCallable:
    """A dependency made by calling an object."""

    def __call__(self, session: Session) -> AsyncSession:
        """Give the session."""
        return session


class Service:
    """A class that holds the session: its constructor can only be sync."""

    def __init__(self, session: Session) -> None:
        """Keep the session."""
        self.session = session


def with_session(session: Session) -> None:
    """Get the session."""


def with_no_user(context: NoUserContext) -> None:
    """Get a context without a user."""


def with_user(context: UserContext) -> None:
    """Get a context with the user of the token."""


def with_api_key(context: ApiKeyContext) -> None:
    """Get a context with the owner of the API key."""


def with_store(store: AuthSessions) -> None:
    """Get the auth session store, whose methods are coroutine functions."""


def without_session(user: current_user, settings: Settings, service: Annotated[Service, Depends()]) -> None:
    """Get what a sync function can use."""


async def is_async(
    session: Session,
    scoped_session: Annotated[AsyncSession, Depends(scoped)],
    called_session: Annotated[AsyncSession, Depends(SyncCallable())],
) -> None:
    """Get the session, and two dependencies that get it."""


@wraps(is_async)
def wrapper(*args: Any, **kwargs: Any) -> Awaitable[None]:  # noqa: ANN401 - whatever the wrapped function takes
    """Return a coroutine, which FastAPI awaits."""
    return is_async(*args, **kwargs)


async def socket(websocket: WebSocket, scoped_session: Annotated[AsyncSession, Depends(scoped)]) -> None:
    """Get a dependency that gets the session."""


def router_of_sync_functions() -> APIRouter:
    """Return routes with the functions above, each of them in more than one."""
    guarded = APIRouter()
    guarded.get("/guarded")(ping)
    guarded.websocket("/socket")(socket)
    router = APIRouter()
    router.include_router(guarded, dependencies=[Depends(guard)])
    # The key is checked, but its context is not given to the endpoint.
    router.get("/key-only", dependencies=[Depends(verify_api_key)])(without_session)
    for endpoint in (with_session, is_async, wrapper, with_no_user, with_user, with_api_key, with_store):
        router.get(f"/{endpoint.__qualname__}")(endpoint)
        router.post(f"/{endpoint.__qualname__}")(endpoint)
    return router


SYNC_FUNCTIONS_ERROR = "are not async def"
# In the order of the routes.
SYNC_FUNCTIONS = (guard, scoped, with_session, SyncCallable, with_no_user, with_user, with_api_key, with_store)
SYNC_FUNCTIONS_GUIDE = "https://davide.mezzogori.com/kwik/migration-2.0/#endpoints"


class TestSyncFunctionsRefused:
    """An application does not start with functions that get what works only with `await`, and cannot await."""

    async def test_each_function_is_named_once_in_the_error(self, settings: BaseKwikSettings) -> None:
        """The error names each endpoint and dependency, of WebSockets and of whole routers too, and no other."""
        names = ", ".join(f"{__name__}.{function.__qualname__}" for function in SYNC_FUNCTIONS)

        with pytest.raises(TypeError, match=f"{SYNC_FUNCTIONS_ERROR}: {re.escape(names)}\\. ") as refused:
            async with running(Kwik(settings=settings, api_router=router_of_sync_functions()).app):
                pass

        assert SYNC_FUNCTIONS_GUIDE in str(refused.value)

    async def test_it_is_refused_before_anything_uses_the_database(
        self, settings: BaseKwikSettings, app_engines: EngineLog
    ) -> None:
        """No engine is created and the seed does not run; the state is that of an application that did not start."""
        seed = AsyncMock()
        app = Kwik(settings=settings, api_router=router_of_sync_functions(), seed_db=seed).app

        with pytest.raises(TypeError, match=SYNC_FUNCTIONS_ERROR):
            async with running(app):
                pass

        seed.assert_not_called()
        assert app_engines.created == []
        assert not hasattr(app.state, "settings")

    async def test_the_functions_of_mounted_routers_are_refused(self, settings: BaseKwikSettings) -> None:
        """A router mounted in an included one, and an application mounted beside the routes, are looked at too."""
        mounted = APIRouter()
        mounted.get("/mounted")(partial(with_session))
        router = APIRouter()
        router.mount("/deep", mounted)
        beside = FastAPI()
        beside.get("/beside")(with_no_user)
        app = Kwik(settings=settings, api_router=router).app
        app.mount("/beside", beside)
        app.mount("/again", app)

        with pytest.raises(TypeError, match=SYNC_FUNCTIONS_ERROR) as refused:
            async with running(app):
                pass

        assert with_session.__qualname__ in str(refused.value)
        assert with_no_user.__qualname__ in str(refused.value)

    async def test_the_functions_of_kwik_are_not_refused(self, settings: BaseKwikSettings) -> None:
        """An application with the built-in routes, all their dependencies and async functions of its own starts."""
        router = build_api_router()
        router.include_router(api_router)
        router.get("/without-session")(without_session)
        app = Kwik(settings=settings, api_router=router).app

        async with running(app):
            assert app.state.settings is settings


class TestProductionOverridesWarning:
    """In production the start-up warns about dependency overrides, which slow down every request."""

    async def test_overrides_in_production_are_named_in_one_warning(
        self, settings: BaseKwikSettings, loguru_messages: list[str]
    ) -> None:
        """One warning names every overridden dependency, a callable object by its class, and says what they cost."""
        app = Kwik(settings=production(settings), api_router=api_router).app
        app.dependency_overrides[_get_settings] = lambda: settings
        app.dependency_overrides[_get_session] = lambda: None
        app.dependency_overrides[bearer_scheme] = lambda: None

        async with running(app):
            warnings = [message for message in loguru_messages if OVERRIDES_WARNING in message]

        assert len(warnings) == 1
        assert "WARNING" in warnings[0]
        for overridden in (_get_settings, _get_session, type(bearer_scheme)):
            assert f"{overridden.__module__}.{overridden.__qualname__}" in warnings[0]

    async def test_production_without_overrides_is_quiet(
        self, settings: BaseKwikSettings, loguru_messages: list[str]
    ) -> None:
        """Without overrides production logs no such warning."""
        async with running(Kwik(settings=production(settings), api_router=api_router).app):
            pass

        assert OVERRIDES_WARNING not in "\n".join(loguru_messages)

    async def test_overrides_in_development_are_not_reported(
        self, settings: BaseKwikSettings, loguru_messages: list[str]
    ) -> None:
        """Outside production, where tests and local runs override dependencies, there is no warning."""
        app = Kwik(settings=settings, api_router=api_router).app
        app.dependency_overrides[_get_settings] = lambda: settings

        async with running(app):
            pass

        assert OVERRIDES_WARNING not in "\n".join(loguru_messages)


class TestLifetimeWarning:
    """In 1.x `ACCESS_TOKEN_EXPIRE_MINUTES` counted for the tokens of auth sessions too."""

    @pytest.mark.parametrize(
        ("changes", "warnings"),
        [
            ({"ACCESS_TOKEN_EXPIRE_MINUTES": SHORT_MINUTES}, 1),
            ({"ACCESS_TOKEN_EXPIRE_MINUTES": SHORT_MINUTES, "SESSION_ACCESS_TOKEN_EXPIRE_MINUTES": SHORT_MINUTES}, 0),
            ({}, 0),
        ],
        ids=["lower", "both", "defaults"],
    )
    @pytest.mark.parametrize("place", ["auth_session_store", "auth_session_store_factory", "override", None])
    async def test_tokens_that_live_longer_than_asked_for(
        self,
        settings: BaseKwikSettings,
        loguru_messages: list[str],
        changes: dict[str, int],
        warnings: int,
        place: str | None,
    ) -> None:
        """With a store the start-up warns when that one is lower than the lifetime of a session's tokens."""
        store = InMemoryAuthSessionStore()
        given = {"auth_session_store": store, "auth_session_store_factory": lambda *_args: store}
        stores = {place: given[place]} if place in given else {}
        app = Kwik(settings=settings.model_copy(update=changes), api_router=api_router, **stores).app
        if place == "override":
            # As applications of 1.x give a store that needs the session of the request.
            app.dependency_overrides[_get_auth_session_store] = lambda: store

        async with running(app):
            found = [message for message in loguru_messages if LIFETIME_WARNING in message]

        assert len(found) == (warnings if place else 0)
        assert all("WARNING" in message for message in found)
