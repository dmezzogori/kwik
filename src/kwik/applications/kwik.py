"""Kwik FastAPI application factory and configuration."""

from __future__ import annotations

from contextlib import asynccontextmanager
from pprint import pformat
from typing import TYPE_CHECKING

from fastapi import Depends, FastAPI
from fastapi.middleware.gzip import GZipMiddleware
from starlette.middleware.cors import CORSMiddleware
from uvicorn.middleware.proxy_headers import ProxyHeadersMiddleware

# The time zone check lives in a module shared with the 2.0 application; its names stay importable from here.
from kwik.applications._time_zone import (  # noqa: F401
    TIME_ZONE_CHECK_CONNECT_TIMEOUT_SECONDS,
    TIME_ZONE_CHECK_TIMEOUT_SECONDS,
    _read_database_time_zone,
    _warn_if_database_time_zone_is_not_utc,
)
from kwik.core.password_policy import configure_password_policy
from kwik.database import create_engine, create_session_factory, session_scope, warn_if_pool_exceeds_connections
from kwik.dependencies.session import _commit_session
from kwik.exceptions import KwikError, kwik_exception_handler, value_error_handler
from kwik.logging import logger
from kwik.settings import redacted_settings_dump

if TYPE_CHECKING:
    from collections.abc import AsyncGenerator, Callable
    from contextlib import AbstractAsyncContextManager

    from fastapi import APIRouter
    from fastapi.telemetry import TelemetryConfig
    from sqlalchemy.orm import Session

    from kwik.auth import AuthSessionStore
    from kwik.settings import BaseKwikSettings


def _make_lifespan(
    settings: BaseKwikSettings,
    seed_db: Callable[[Session, BaseKwikSettings], None] | None = None,
) -> Callable[[FastAPI], AbstractAsyncContextManager]:
    """
    Create a lifespan context manager for FastAPI application.

    This function creates and returns an async context manager that handles
    the application startup and shutdown lifecycle. During startup, it
    initializes the database engine and session factory, storing them in
    the app state. It also seeds the database if a seeding callable is provided.
    During shutdown, it cleans up resources and disposes
    of the database engine.

    Parameters
    ----------
    settings : BaseKwikSettings
        Application settings containing database configuration and environment details.
    seed_db : Callable[[Session], None]
        Function to seed the database.

    Returns
    -------
    Callable[[FastAPI], AbstractAsyncContextManager]
        An async context manager function that can be used as FastAPI's lifespan parameter.

    """

    @asynccontextmanager
    async def _lifespan(app: FastAPI) -> AsyncGenerator[None, None]:
        _engine = create_engine(settings=settings)
        try:
            warn_if_pool_exceeds_connections(settings)
            await _warn_if_database_time_zone_is_not_utc(_engine)
            _session_local = create_session_factory(engine=_engine)

            if seed_db is not None:
                with session_scope(session=_session_local(), commit=True) as _session:
                    seed_db(_session, settings)
        except BaseException:
            # The yield below is not reached, so its clean-up will not dispose of the engine.
            _engine.dispose()
            raise

        # Store in app state for middleware access
        app.state.settings = settings
        app.state.SessionLocal = _session_local

        try:
            logger.debug("Kwik application lifespan started.")
            logger.opt(lazy=True).debug(
                "Initializing Kwik application with settings: {}",
                lambda: pformat(redacted_settings_dump(settings)),
            )
            yield
        finally:
            # Clean up app state
            delattr(app.state, "settings")
            delattr(app.state, "SessionLocal")

            _engine.dispose()

            logger.debug("Kwik application lifespan ended.")

    return _lifespan


class Kwik:
    """
    Kwik Application is a thin and opinionated wrapper around FastAPI.

    It instantiates the FastAPI application and adds some middlewares.
    It automatically registers all the endpoints from the api_router.
    Every route commits its database session after the endpoint returns and
    before the response is sent, so clients never read ahead of a write.

    With an ``auth_session_store`` every bearer-authenticated request checks that its
    token's session is still active; without one the application behaves as kwik 1.13.
    """

    def __init__(
        self,
        *,
        settings: BaseKwikSettings,
        api_router: APIRouter,
        seed_db: Callable[[Session, BaseKwikSettings], None] | None = None,
        auth_session_store: AuthSessionStore | None = None,
        telemetry: TelemetryConfig | None = None,
    ) -> None:
        """
        Initialize Kwik application with API router and an optional auth session store.

        `telemetry` is passed unchanged to `FastAPI(telemetry=...)`, which configures FastAPI's
        native OpenTelemetry instrumentation (for example `{"tracing": False}`); `None` keeps
        FastAPI's defaults.
        """
        self.settings = settings
        self._seed_db = seed_db
        self._auth_session_store = auth_session_store
        self._telemetry = telemetry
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

    def _init_fastapi_app(self, *, api_router: APIRouter) -> FastAPI:
        """
        Initialize the FastAPI application.

        Based on the settings, it will also add the websockets on_startup and on_shutdown events.
        Register the api_router.
        Register the KwikException handler.
        Customize the swagger UI.
        """
        app = FastAPI(
            telemetry=self._telemetry,
            title=self.settings.PROJECT_NAME,
            # Without an OpenAPI URL FastAPI serves neither the document nor /docs and /redoc.
            openapi_url=f"{self.settings.API_V1_STR}/openapi.json" if self.settings.EXPOSE_DOCS else None,
            debug=self.settings.DEBUG,
            redirect_slashes=False,
            lifespan=_make_lifespan(self.settings, self._seed_db),
            # Commit every route's session before its response is sent.
            dependencies=[Depends(_commit_session, scope="function")],
        )
        # Set here rather than in the lifespan so it is readable before startup.
        app.state.auth_session_store = self._auth_session_store

        app.add_middleware(ProxyHeadersMiddleware)
        app.add_middleware(GZipMiddleware)

        if self.settings.BACKEND_CORS_ORIGINS:
            app.add_middleware(
                CORSMiddleware,
                # str(AnyHttpUrl) ends in "/", which no browser Origin header does.
                allow_origins=tuple(str(origin).rstrip("/") for origin in self.settings.BACKEND_CORS_ORIGINS),
                allow_credentials=True,
                allow_methods=["*"],
                allow_headers=["*"],
                expose_headers=["content-disposition"],
            )

        app.include_router(api_router, prefix=self.settings.API_V1_STR)

        app.exception_handler(KwikError)(kwik_exception_handler)
        app.exception_handler(ValueError)(value_error_handler)

        return app


__all__ = ["Kwik"]
