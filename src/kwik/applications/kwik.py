"""Kwik FastAPI application factory and configuration."""

import os
import sys
from contextlib import asynccontextmanager, nullcontext
from pprint import pformat
from typing import TYPE_CHECKING, Any

import anyio
from fastapi import APIRouter, Depends, FastAPI
from fastapi.exceptions import RequestValidationError
from fastapi.middleware.gzip import GZipMiddleware
from fastapi.routing import APIRoute
from sqlalchemy.exc import IntegrityError, OperationalError
from sqlalchemy.exc import TimeoutError as PoolTimeoutError
from sqlalchemy.orm.exc import StaleDataError
from starlette.middleware.cors import CORSMiddleware
from uvicorn.middleware.proxy_headers import ProxyHeadersMiddleware

from kwik._body_limit import BodyLimitAnswerMiddleware, BodyLimitMiddleware
from kwik._cache_header import CacheControlMiddleware
from kwik._callables import describe_callable, is_coroutine_callable, is_sync_function
from kwik._loop_watch import FRAMEWORKS, watch_loop
from kwik._proxy import ProxyCountMiddleware, UnknownProxyMiddleware
from kwik._removed_names import MIGRATION_GUIDE
from kwik._request_id import RequestIdentityMiddleware, make_error_handler
from kwik._routes import _iter_routes, iter_all_routes, with_dependencies
from kwik._state import ServedFastAPI, serving
from kwik._streams import StreamHintMiddleware
from kwik.api.endpoints.password_reset import password_reset_router
from kwik.applications._time_zone import _check_database
from kwik.auth import PasswordResetLimiters
from kwik.auth.limiter import _check_limiter
from kwik.auth.store import _check_store, _check_store_factory
from kwik.core.password_policy import configure_password_policy
from kwik.database import (
    async_session_scope,
    create_async_engine,
    create_async_session_factory,
    warn_if_pool_exceeds_connections,
)
from kwik.dependencies.api_key import _verify_api_key
from kwik.dependencies.context import _get_no_user_context, _get_user_context
from kwik.dependencies.session import _commit_session, _get_session
from kwik.dependencies.token import _get_auth_session_store
from kwik.dependencies.users import _bearer_user
from kwik.exceptions import (
    KwikError,
    integrity_error_handler,
    kwik_exception_handler,
    operational_error_handler,
    pool_timeout_handler,
    stale_data_error_handler,
    value_error_handler,
)
from kwik.exceptions.handler import _invalid_request_handler
from kwik.logging import _take_servers_again, logger
from kwik.models._registry import check_models, close, require
from kwik.routers import route_access
from kwik.settings import _settings_to_keep, redacted_settings_dump

if TYPE_CHECKING:
    from collections.abc import AsyncGenerator, Awaitable, Callable
    from contextlib import AbstractAsyncContextManager

    from fastapi.dependencies.models import Dependant
    from fastapi.requests import HTTPConnection
    from fastapi.telemetry import TelemetryConfig
    from sqlalchemy.ext.asyncio import AsyncSession

    from kwik.auth import AuthSessionStore, LoginLimiter, PasswordReset, SignInEvent
    from kwik.database import KwikAsyncSession
    from kwik.settings import BaseKwikSettings

    type SeedDb = Callable[[KwikAsyncSession, BaseKwikSettings], Awaitable[object]]
    type OnSignInEvent = Callable[[SignInEvent, KwikAsyncSession], Awaitable[object]]
    type SendPasswordReset = Callable[[PasswordReset], Awaitable[object]]
    type AuthSessionStoreFactory = Callable[[HTTPConnection | None, AsyncSession, BaseKwikSettings], AuthSessionStore]

# The proxy that is believed without a setting, as uvicorn does it.
_THIS_HOST = "127.0.0.1"

_REFRESH_COOKIE_SECTION = "https://davide.mezzogori.com/kwik/authentication/#refresh-cookie"

# The networks that everybody is in, which believe as many as `*`.
_EVERY_NETWORK = {"0.0.0.0/0", "::/0"}

# The package with kwik's own routes, all of which work with users.
_ENDPOINTS = "kwik.api.endpoints"

# What the lifespan puts on the application's state, and removes when it ends.
_LIFESPAN_STATE = ("settings", "SessionLocal")

# The dependencies whose value works only with `await`: an async session, what holds one, and the auth session store.
_AWAITED_DEPENDENCIES = (
    _get_session,
    _get_no_user_context,
    _get_user_context,
    _verify_api_key,
    _get_auth_session_store,
)


def _warn_if_overrides_in_production(app: FastAPI, settings: BaseKwikSettings) -> None:
    """Warn when a production application starts with dependency overrides, which slow down every request."""
    if settings.APP_ENV != "production" or not app.dependency_overrides:
        return
    logger.warning(
        "Dependency overrides are set in production: {}. With any override FastAPI rebuilds every request's "
        "dependency graph, which slows down all of them; keep overrides for tests.",
        ", ".join(describe_callable(dependency) for dependency in app.dependency_overrides),
    )


def _has_store(app: FastAPI) -> bool:
    """Return whether the application has auth sessions, however it has got its store."""
    return (
        app.state.auth_session_store is not None
        or app.state.auth_session_store_factory is not None
        or _get_auth_session_store in app.dependency_overrides
    )


def _warn_if_session_tokens_live_longer(app: FastAPI, settings: BaseKwikSettings) -> None:
    """Warn when the tokens of auth sessions live longer than the lifetime that kwik 1 took for them too."""
    if not _has_store(app) or settings.ACCESS_TOKEN_EXPIRE_MINUTES >= settings.SESSION_ACCESS_TOKEN_EXPIRE_MINUTES:
        return
    logger.warning(
        "The access tokens of auth sessions live {} minutes, longer than the {} of ACCESS_TOKEN_EXPIRE_MINUTES. Since "
        "kwik 2.0 that one counts only for tokens without a session: set SESSION_ACCESS_TOKEN_EXPIRE_MINUTES, and take "
        "ACCESS_TOKEN_EXPIRE_MINUTES out.",
        settings.SESSION_ACCESS_TOKEN_EXPIRE_MINUTES,
        settings.ACCESS_TOKEN_EXPIRE_MINUTES,
    )


def _warn_if_clients_choose_their_address(app: FastAPI, settings: BaseKwikSettings) -> None:
    """Warn when a limit goes by an address that every client can write into a header."""
    if app.state.login_limiter is None and app.state.send_password_reset is None:
        return
    if not settings.PROXY_HEADERS or settings.PROXY_COUNT is not None:
        return
    name, trusted = "KWIK_FORWARDED_ALLOW_IPS", settings.FORWARDED_ALLOW_IPS
    if trusted is None:
        # The variable by which the server goes then.
        name, trusted = "FORWARDED_ALLOW_IPS", os.environ.get("FORWARDED_ALLOW_IPS")
    if trusted is not None and (trusted == "*" or _EVERY_NETWORK & {part.strip() for part in trusted.split(",")}):
        logger.warning(
            "With {}={} every client can choose its address, so a limit by address stops nobody. Set "
            "KWIK_FORWARDED_ALLOW_IPS to the address of the proxy, or KWIK_PROXY_COUNT to the number of them. See "
            "https://davide.mezzogori.com/kwik/proxy/",
            name,
            trusted,
        )


def _warn_if_cookies_go_over_http(settings: BaseKwikSettings) -> None:
    """Warn when a production application lets browsers send the cookies of kwik over plain http."""
    if settings.APP_ENV == "production" and not settings.COOKIE_SECURE:
        logger.warning(
            "With KWIK_COOKIE_SECURE=false a browser sends the cookies of kwik over plain http too, where anybody on "
            "the way can read them. It is for a development without https: take it out in production."
        )


def _describe_refresh_cookie(app: FastAPI, settings: BaseKwikSettings) -> None:
    """Say what the cookie for the refresh token needs, and who can use it besides the application's own pages."""
    if settings.REFRESH_TOKEN_COOKIE is None:
        return
    if not _has_store(app):
        logger.warning(
            "KWIK_REFRESH_TOKEN_COOKIE is set, but there is no refresh token without auth sessions, so no cookie "
            "either: give Kwik an auth_session_store or an auth_session_store_factory. See {}",
            _REFRESH_COOKIE_SECTION,
        )
    if settings.BACKEND_CORS_ORIGINS:
        # No warning: a frontend on a host of its own has to be there.
        logger.info(
            "The refresh token is in a cookie, so a page of each of these origins can act as whoever is signed in and "
            "visits it: {}. Take out of KWIK_BACKEND_CORS_ORIGINS what is not yours or not needed. See {}",
            ", ".join(str(origin).rstrip("/") for origin in settings.BACKEND_CORS_ORIGINS),
            _REFRESH_COOKIE_SECTION,
        )


def _has_to_await(dependant: Dependant) -> bool:
    """Return whether a function gets a session, a context or the store as an argument, not only depends on one."""
    return any(
        dependency.name is not None and any(dependency.call is known for known in _AWAITED_DEPENDENCIES)
        for dependency in dependant.dependencies
    )


def _refuse_sync_functions(app: FastAPI) -> None:
    """
    Raise `TypeError` for endpoints and dependencies that get what works only with ``await`` and are not ``async def``.

    That is an async session, a context, or the auth session store. Such a function cannot await what it calls, and
    fails in silence: a guard that tests the result of a statement lets everyone in, and a revocation revokes nothing.
    One that only passes on what it gets is refused too, since nothing tells the two apart.

    Looked at are the endpoints of HTTP and WebSocket routes, also of routers and applications that are mounted, and
    their dependencies at any depth: functions, methods, objects with a ``__call__`` and what a ``functools.partial``
    calls. Not looked at are

    - a class that is a dependency, whose constructor cannot be async, and a function that gets one of the three
      through such a class or another dependency, and not from kwik itself;
    - what stands in ``app.dependency_overrides``, and what a request does not resolve, as a background task;
    - a route that is added after the start, and an application that is mounted inside an ASGI middleware.
    """
    # A dict, not a set, for the order of the routes.
    found: dict[str, None] = {}
    for _, route in iter_all_routes(app):
        dependant: Dependant | None = getattr(route, "dependant", None)
        if dependant is None:
            continue
        for each in with_dependencies(dependant):
            if _has_to_await(each) and is_sync_function(each.call):
                found[describe_callable(each.call)] = None
    if found:
        msg = (
            "the application cannot start: these functions get an async database session, a kwik context or the auth "
            f"session store and are not async def: {', '.join(found)}. A coroutine that nobody awaits does not run, "
            "and in a condition it is always true. Make them async def, also when they only pass on what they get, and "
            "give blocking work in them to kwik.concurrency.run_blocking; see the migration guide: "
            f"{MIGRATION_GUIDE}#endpoints"
        )
        raise TypeError(msg)


def _refuse_undeclared_access(app: FastAPI) -> None:
    """Raise `TypeError` for the routes that ask who is calling and do not say who may call them."""
    # A dict, not a set, for the order of the routes.
    found = dict.fromkeys(f"{row.method} {row.path}" for row in route_access(app) if row.requires == "undeclared")
    if found:
        msg = (
            "the application cannot start: these routes ask who is calling and do not say who may call them: "
            f"{', '.join(found)}. Give each the permissions that it needs, with has_permission or has_any_permission, "
            "or say with signed_in_only() that every signed-in user may call it, or with declares_access() that a "
            "check of your own decides; see "
            "https://davide.mezzogori.com/kwik/writing-endpoints/#declared-access"
        )
        raise TypeError(msg)


def _refuse_missing_models(app: FastAPI) -> None:
    """
    Raise `ModelNotDeclaredError` for a table of kwik that the application needs and has no class for.

    A route needs the class for users when it asks who is calling, and also when it is one of kwik's own, as those for
    the login and for a new password. The health routes are not among these.

    This is not in the constructor, after which an application may include more routes. A class for a table that has
    none by now is refused from now on: this check would have missed it.
    """
    check_models()
    needing: dict[str, list[str]] = {"users": [], "api_keys": []}
    for path, route in iter_all_routes(app):
        dependant: Dependant | None = getattr(route, "dependant", None)
        if dependant is None:
            continue
        calls = [each.call for each in with_dependencies(dependant)]
        # What asks for the user of a token goes through `_bearer_user`, at some depth.
        is_of_kwik = str(getattr(route.endpoint, "__module__", "")).startswith(f"{_ENDPOINTS}.")
        if is_of_kwik or any(call is _bearer_user for call in calls):
            needing["users"].append(path)
        if any(call is _verify_api_key for call in calls):
            needing["api_keys"].append(path)
    for table, paths in needing.items():
        if paths:
            others = f" and {len(paths) - 1} more" if len(paths) > 1 else ""
            what = "the users of kwik are" if table == "users" else "the API keys of kwik are"
            require(table, f"the application cannot start: {what} needed by the route {paths[0]}{others}")
    close()


def _packages_of(app: FastAPI) -> set[str]:
    """
    Return the packages in which the endpoints of an application are.

    Those of kwik and FastAPI, which has the routes for the documentation, are left out, or the line that blocks would
    be one of theirs.
    """
    modules = {str(getattr(route.endpoint, "__module__", "")) for _, route in iter_all_routes(app)}
    return {name.partition(".")[0] for name in modules} - FRAMEWORKS - sys.stdlib_module_names - {""}


def _watch(app: FastAPI, settings: BaseKwikSettings) -> AbstractAsyncContextManager[None]:
    """Return what looks at the event loop while the application runs, if the settings ask for it."""
    if settings.EVENT_LOOP_STALL_SECONDS is None:
        return nullcontext()
    return watch_loop(stall_seconds=settings.EVENT_LOOP_STALL_SECONDS, packages=_packages_of(app))


def _make_lifespan(
    settings: BaseKwikSettings,
    seed_db: SeedDb | None = None,
    *,
    require_declared_access: bool = False,
) -> Callable[[FastAPI], AbstractAsyncContextManager[None]]:
    """
    Create a lifespan context manager for FastAPI application.

    This function creates and returns an async context manager that handles
    the application startup and shutdown lifecycle. Startup first refuses, with
    a `TypeError`, endpoints and dependencies that get a database session, a
    context or the auth session store and are not ``async def``, and, where it is
    asked to, routes that do not say who may call them, and with a
    `ModelNotDeclaredError` a table of kwik that has no class and that a route
    or another class needs. It then creates
    the async database engine and session factory, storing the factory and the
    settings in the app state, and seeds the database if a seeding coroutine
    function is provided. However the lifespan ends (a failed or cancelled
    startup, a shutdown, a cancellation of its task) it removes both from the app
    state and disposes of the database engine.

    Parameters
    ----------
    settings : BaseKwikSettings
        Application settings containing database configuration and environment details.
    seed_db : Callable[[KwikAsyncSession, BaseKwikSettings], Awaitable[object]]
        Coroutine function to seed the database; what it returns is not used.
    require_declared_access : bool
        Whether to refuse a route that asks who is calling and does not say who may call it.

    Returns
    -------
    Callable[[FastAPI], AbstractAsyncContextManager]
        An async context manager function that can be used as FastAPI's lifespan parameter.

    """

    @asynccontextmanager
    async def _lifespan(app: FastAPI) -> AsyncGenerator[None]:
        # First, so that whatever fails is in the log.
        _take_servers_again()
        _refuse_sync_functions(app)
        if require_declared_access:
            _refuse_undeclared_access(app)
        _refuse_missing_models(app)
        engine = create_async_engine(settings)
        try:
            warn_if_pool_exceeds_connections(settings)
            app.state.SessionLocal = create_async_session_factory(engine)
            app.state.settings = settings
            await _check_database(engine)

            if seed_db is not None:
                # Noted here too, for who runs the lifespan without the application around it.
                with serving(app):
                    async with async_session_scope(session=app.state.SessionLocal(), commit=True) as session:
                        await seed_db(session, settings)

            _warn_if_overrides_in_production(app, settings)
            _warn_if_session_tokens_live_longer(app, settings)
            _warn_if_clients_choose_their_address(app, settings)
            _warn_if_cookies_go_over_http(settings)
            _describe_refresh_cookie(app, settings)
            logger.debug("Kwik application lifespan started.")
            logger.opt(lazy=True).debug(
                "Initializing Kwik application with settings: {}",
                lambda: pformat(redacted_settings_dump(settings)),
            )
            async with _watch(app, settings):
                yield
        finally:
            for name in _LIFESPAN_STATE:
                if hasattr(app.state, name):
                    delattr(app.state, name)

            # Shielded: in a cancelled AnyIO scope a driver that waits to close its connections would be interrupted.
            with anyio.CancelScope(shield=True):
                await engine.dispose()

            logger.debug("Kwik application lifespan ended.")

    return _lifespan


def _missing_routes(router: APIRouter, own: APIRouter) -> APIRouter:
    """
    Return the routes of `router` for which `own` has none with the same method and path.

    The first one is served in any case, but the OpenAPI document would describe the last one.
    """
    served = {(method, path) for path, route in _iter_routes(own.routes) for method in route.methods or ()}
    missing = APIRouter()
    missing.routes.extend(
        route
        for route in router.routes
        if isinstance(route, APIRoute) and not {(method, route.path) for method in route.methods or ()} & served
    )
    return missing


class Kwik:
    """
    Kwik Application is a thin and opinionated wrapper around FastAPI.

    It instantiates the FastAPI application and adds some middlewares.
    It automatically registers all the endpoints from the api_router.
    Every route commits its database session after the endpoint returns and
    before the response is sent, so clients never read ahead of a write.
    The application does not start when an endpoint or a dependency that gets a session, a context
    or the auth session store from kwik is not ``async def``: the lifespan raises `TypeError`.

    With an ``auth_session_store``, or an ``auth_session_store_factory`` that builds one per
    request, every bearer-authenticated request checks that its token's session is still active;
    without either there are no sessions, and a token is valid until it expires or the password changes.
    """

    def __init__(  # noqa: PLR0913
        self,
        *,
        settings: BaseKwikSettings | None = None,
        api_router: APIRouter,
        seed_db: SeedDb | None = None,
        auth_session_store: AuthSessionStore | None = None,
        auth_session_store_factory: AuthSessionStoreFactory | None = None,
        login_limiter: LoginLimiter | None = None,
        send_password_reset: SendPasswordReset | None = None,
        password_reset_limiters: PasswordResetLimiters | None = None,
        on_sign_in_event: OnSignInEvent | None = None,
        telemetry: TelemetryConfig | None = None,
        require_declared_access: bool = False,
    ) -> None:
        """
        Initialize Kwik application with API router and an optional auth session store.

        Without `settings` the application has those that `kwik.settings.use_settings` was given. It keeps them for its
        life, so what it is given later changes nothing. An argument wins, and is for this application alone.
        What `use_settings` has returned counts as no argument.

        `seed_db` is a coroutine function called with a database session and the settings at every
        start-up; the session is committed when it returns and rolled back when it raises.
        `kwik.seed.seed_admin_user` is one: it creates the built-in permissions and the first administrator.

        `auth_session_store_factory` is called with the request or WebSocket, its database session
        and the settings, and returns the store, so a store bound to that session needs no dependency
        override. Outside both (`kwik.auth.store_for`) it gets None instead of the request. It is a
        plain function that always returns a store, an object with every method of
        `AuthSessionStore`: whatever else it returns, None included, fails the request with a
        `TypeError`. The methods of a store, passed or built, are coroutine functions. An
        application without a store passes neither argument. The store and the factory are held in
        `app.state.auth_session_store` and `app.state.auth_session_store_factory`, readable before
        start-up; either may be assigned there after construction, and the lifespan leaves both alone.

        `login_limiter` slows down the guessing of passwords at the routes that check one, and at a
        login of your own with `kwik.auth.limited_attempt`. `kwik.auth.InMemoryLoginLimiter` is one.
        Without it nothing is limited. It is held in `app.state.login_limiter`, as the store is.

        `send_password_reset` is a coroutine function that sends somebody a link for a new password. With
        it the application has `POST /login/request-password-reset`, which calls the function after the
        answer, and `POST /login/check-reset-token`; a route of the `api_router` at the same path stays in
        their place. `password_reset_limiters` replaces the two limits on asking for a link. Both are
        held in `app.state` under their names.

        `on_sign_in_event` is a coroutine function that is told who signs in, who is refused, and which
        sessions end. It gets a `kwik.auth.SignInEvent` and a database session of its own, which is
        committed when it returns. It is called when a route has ended, committed or rolled back, and
        before the answer goes out. An error in it goes into the log and changes no answer. It is held in
        `app.state.on_sign_in_event`.

        `telemetry` is passed unchanged to `FastAPI(telemetry=...)`, which configures FastAPI's
        native OpenTelemetry instrumentation (for example `{"tracing": False}`); `None` keeps
        FastAPI's defaults.

        With `require_declared_access` the application does not start while a route asks who is calling
        and does not say who may call it: the lifespan raises `TypeError` with the method and the path of
        each. A route says it with `has_permission`, `has_any_permission`, `signed_in_only` or
        `declares_access`. `kwik.routers.route_access` lists what each route says.

        Raises
        ------
        TypeError
            When there are neither `settings` nor those of `use_settings`, `seed_db` is neither a coroutine
            function nor an object with an async `__call__`, `auth_session_store` is a class, lacks a method
            or has one that is no coroutine function, `auth_session_store_factory` is a coroutine function, a
            generator function or an async generator function, none of which returns the store,
            `login_limiter` is a class, lacks a method or has one that is no coroutine function, or
            `send_password_reset` or `on_sign_in_event` is no coroutine function.
        ValueError
            When both `auth_session_store` and `auth_session_store_factory` are given, or
            `password_reset_limiters` without `send_password_reset`.

        """
        if seed_db is not None and not is_coroutine_callable(seed_db):
            msg = f"seed_db must be a coroutine function (async def), and {describe_callable(seed_db)} is not"
            raise TypeError(msg)
        if auth_session_store is not None:
            _check_store(auth_session_store)
        if auth_session_store_factory is not None:
            _check_store_factory(auth_session_store_factory)
        if auth_session_store is not None and auth_session_store_factory is not None:
            msg = "pass auth_session_store or auth_session_store_factory, not both"
            raise ValueError(msg)
        if login_limiter is not None:
            _check_limiter(login_limiter, "login_limiter")
        for name, function in (("send_password_reset", send_password_reset), ("on_sign_in_event", on_sign_in_event)):
            if function is not None and not is_coroutine_callable(function):
                msg = f"{name} must be a coroutine function (async def), and {describe_callable(function)} is not"
                raise TypeError(msg)
        if password_reset_limiters is not None and send_password_reset is None:
            msg = "password_reset_limiters needs send_password_reset: without it nobody can ask for a link"
            raise ValueError(msg)
        settings = _settings_to_keep(settings, "Kwik", "Kwik(settings=Settings(), ...)")
        self.settings = settings
        self._seed_db = seed_db
        self._auth_session_store = auth_session_store
        self._auth_session_store_factory = auth_session_store_factory
        self._login_limiter = login_limiter
        self._send_password_reset = send_password_reset
        self._password_reset_limiters = password_reset_limiters
        self._on_sign_in_event = on_sign_in_event
        self._telemetry = telemetry
        self._require_declared_access = require_declared_access
        configure_password_policy(min_length=settings.PASSWORD_MIN_LENGTH)
        self._app = self._init_fastapi_app(api_router=api_router)

        logger.info(
            f"Kwik App running on {settings.PROTOCOL}://{settings.BACKEND_HOST}:{settings.BACKEND_PORT}",
        )
        if settings.EXPOSE_DOCS:
            logger.info(
                f"Swagger available at {settings.PROTOCOL}://{settings.BACKEND_HOST}:{settings.BACKEND_PORT}/docs",
            )

    @property
    def app(self) -> FastAPI:
        """Get the FastAPI application instance."""
        return self._app

    def _cors_arguments(self) -> dict[str, Any]:
        """Return the arguments of `CORSMiddleware`. The header with the id of a request is always exposed."""
        exposed = self.settings.BACKEND_CORS_EXPOSE_HEADERS
        header = self.settings.REQUEST_ID_HEADER
        if header is not None and header.lower() not in {each.lower() for each in exposed}:
            exposed = [*exposed, header]
        return {
            # str(AnyHttpUrl) ends in "/", which no browser Origin header does.
            "allow_origins": tuple(str(origin).rstrip("/") for origin in self.settings.BACKEND_CORS_ORIGINS),
            "allow_credentials": True,
            "allow_methods": self.settings.BACKEND_CORS_ALLOW_METHODS,
            "allow_headers": self.settings.BACKEND_CORS_ALLOW_HEADERS,
            "expose_headers": exposed,
        }

    def _add_middlewares(self, app: FastAPI) -> None:
        """
        Add the middlewares, each one around those before it.

        CORS comes only when origins are configured, and the ids of requests with the answer to an unhandled error, the
        limit for the bodies and the Cache-Control of the answers when the settings ask for them.
        """
        if self.settings.REQUEST_MAX_BYTES is not None:
            # Inside the others. `FastAPI(max_body_size=...)` would answer outside CORS and without the request id.
            app.add_middleware(BodyLimitMiddleware, max_body_size=self.settings.REQUEST_MAX_BYTES)
        if self.settings.PROXY_HEADERS:
            trusted = self.settings.FORWARDED_ALLOW_IPS
            if self.settings.PROXY_COUNT is None:
                known = _THIS_HOST if trusted is None else trusted
                app.add_middleware(ProxyHeadersMiddleware, trusted_hosts=known)
                app.add_middleware(UnknownProxyMiddleware, trusted=known)
            else:
                app.add_middleware(ProxyCountMiddleware, count=self.settings.PROXY_COUNT, trusted=trusted)
        app.add_middleware(StreamHintMiddleware)
        if self.settings.RESPONSE_COMPRESSION:
            app.add_middleware(GZipMiddleware)

        cors = self._cors_arguments() if self.settings.BACKEND_CORS_ORIGINS else None
        header = self.settings.REQUEST_ID_HEADER
        if header is not None or self.settings.REQUEST_MAX_BYTES is not None:
            # With the ids alone for the limit of a route, whose error would be an unhandled one otherwise.
            app.add_middleware(BodyLimitAnswerMiddleware)
        if header is not None:
            app.add_middleware(RequestIdentityMiddleware, header=header)
            app.exception_handler(Exception)(make_error_handler(header, cors))
        if self.settings.API_CACHE_CONTROL is not None:
            app.add_middleware(
                CacheControlMiddleware, path=self.settings.API_V1_STR, value=self.settings.API_CACHE_CONTROL
            )
        if cors is not None:
            app.add_middleware(CORSMiddleware, **cors)

    def _init_fastapi_app(self, *, api_router: APIRouter) -> FastAPI:
        """
        Initialize the FastAPI application.

        Set the lifespan and the app-wide commit of every route's session.
        Hold on the app state the auth session store, its factory, what limits logins and resets, and who hears of them.
        Add the middlewares.
        Register the api_router, and the routes for a forgotten password where the application sends a link.
        Register the handlers of `KwikError`, of `ValueError` and of the errors of the database that have an answer.
        """
        app = ServedFastAPI(
            telemetry=self._telemetry,
            title=self.settings.PROJECT_NAME,
            # Without an OpenAPI URL FastAPI serves neither the document nor /docs and /redoc.
            openapi_url=f"{self.settings.API_V1_STR}/openapi.json" if self.settings.EXPOSE_DOCS else None,
            debug=self.settings.DEBUG,
            redirect_slashes=False,
            lifespan=_make_lifespan(
                self.settings, self._seed_db, require_declared_access=self._require_declared_access
            ),
            # Commit every route's session before its response is sent.
            dependencies=[Depends(_commit_session, scope="function")],
        )
        app.made_with = self.settings
        # Set here rather than in the lifespan so they are readable before startup.
        app.state.auth_session_store = self._auth_session_store
        app.state.auth_session_store_factory = self._auth_session_store_factory
        app.state.login_limiter = self._login_limiter
        app.state.send_password_reset = self._send_password_reset
        app.state.password_reset_limiters = self._password_reset_limiters
        app.state.on_sign_in_event = self._on_sign_in_event
        if self._send_password_reset is not None and self._password_reset_limiters is None:
            app.state.password_reset_limiters = PasswordResetLimiters()

        self._add_middlewares(app)

        app.include_router(api_router, prefix=self.settings.API_V1_STR)
        if self._send_password_reset is not None:
            app.include_router(_missing_routes(password_reset_router, api_router), prefix=self.settings.API_V1_STR)

        app.exception_handler(KwikError)(kwik_exception_handler)
        app.exception_handler(ValueError)(value_error_handler)
        app.exception_handler(RequestValidationError)(_invalid_request_handler)
        app.exception_handler(PoolTimeoutError)(pool_timeout_handler)
        app.exception_handler(OperationalError)(operational_error_handler)
        app.exception_handler(IntegrityError)(integrity_error_handler)
        app.exception_handler(StaleDataError)(stale_data_error_handler)

        return app


__all__ = ["Kwik"]
