"""
Kwik application runner with intelligent server selection.

This module provides the main `run()` function that automatically selects and configures
the appropriate ASGI server based on the environment and application type:

Server Selection Logic:
- **Development (APP_ENV="development")**: Uses Uvicorn with hot-reload capabilities,
  optimized HTTP tools, and WebSocket support for fast development iteration.

- **Production (APP_ENV="production")**: Uses Gunicorn with custom Uvicorn workers
  for better process management, load handling, and stability in production environments.

Input Types:
- **String "<module>:<name>"**: For running external applications (e.g., "myapp.main:kwik_app")
  - The name is that of a Kwik object in the module
  - Hot-reload is automatically enabled in development mode

- **Kwik application instance**: For running pre-configured Kwik applications
  - Hot-reload is disabled (application is already instantiated)
  - Direct FastAPI app access through the .app attribute

Configuration:
- Server settings come from the `settings` argument, else from the Kwik instance's settings,
  else from a `ServerSettings` read from the environment. `run()` never builds the full
  `BaseKwikSettings`, so it needs no secret key to start an application given as a string in production.
- Production server uses KwikUvicornWorker for optimized performance
- Development server uses direct uvicorn.run() for simplicity and debugging
"""

from __future__ import annotations

from typing import TYPE_CHECKING, Final

import uvicorn

from kwik.settings import ServerSettings

from .gunicorn import KwikGunicornApplication

if TYPE_CHECKING:
    from .kwik import Kwik

# The levels of LOG_LEVEL that a server does not have, and what it gets in their place. The others have the same names.
_UVICORN_LEVELS: Final = {"SUCCESS": "info"}
_GUNICORN_LEVELS: Final = {"SUCCESS": "info", "TRACE": "debug"}


def run(kwik_app: str | Kwik, *, settings: ServerSettings | None = None) -> None:
    """
    Run a Kwik application using the optimal server configuration for the current environment.

    This function intelligently selects between Uvicorn (development) and Gunicorn (production)
    based on the APP_ENV setting, and handles both strings of the form "<module>:<name>" and Kwik application instances.

    Args:
        kwik_app: Either a string of the form "<module>:<name>", with the name of a Kwik object in the module,
                 or a Kwik application instance with direct access to the underlying FastAPI app.
        settings: Server settings to run with. Defaults to the Kwik instance's settings, or, for a
                 string, to ``ServerSettings()`` read from the environment.

    Behavior:
        **String input (e.g., "myproject.main:kwik_app")**:
        - Constructs the app path as "{kwik_app}.app", the FastAPI application of the Kwik object
        - Enables hot-reload in development mode for file change detection
        - Suitable for running external applications or development workflows

        **Kwik instance input**:
        - Uses the pre-configured FastAPI app via kwik_app.app
        - Disables hot-reload (application already instantiated)
        - Typical for production deployments with pre-built applications

    Server Selection:
        - **Development (APP_ENV="development")**: Uvicorn with optimized settings:
          - HTTP tools for performance
          - WebSocket support enabled
          - Proxy headers handling
          - Hot-reload based on input type

        - **Production (APP_ENV="production")**: Gunicorn with KwikUvicornWorker:
          - Multi-process worker management
          - Optimized Uvicorn workers with HTTP tools and WebSocket support
          - Better resource utilization and fault tolerance

    Configuration Sources (from ``settings``, see above):
        - APP_ENV: Server selection
        - BACKEND_HOST, BACKEND_PORT: Server binding address
        - BACKEND_WORKERS: Number of worker processes
        - HOTRELOAD: Development hot-reload setting (overridden by input type)
        - LOG_LEVEL: Logging verbosity
        - FORWARDED_ALLOW_IPS, PROXY_HEADERS: The proxies that are believed about the client
        - PROXY_COUNT: With it the server leaves the headers of the proxies to the application

    Note:
        This function blocks until the server is stopped. It's designed to be the main
        entry point for application execution.

    """
    if settings is None:
        # Only the server options are read here: building the full BaseKwikSettings would require the
        # secret key, which the application's own settings may read from a source not visible here.
        settings = ServerSettings() if isinstance(kwik_app, str) else kwik_app.settings

    # Load server configuration from settings
    reload = settings.HOTRELOAD  # Base hot-reload setting from configuration
    workers = settings.BACKEND_WORKERS  # Number of worker processes
    # An application that counts its proxies needs the address of whoever has opened the connection.
    server_reads_proxy_headers = settings.PROXY_HEADERS and settings.PROXY_COUNT is None

    # Determine application path and hot-reload behavior based on input type
    if isinstance(kwik_app, str):
        # String input: construct the path of the ASGI application
        # Expected format: "myproject.main:kwik_app" -> "myproject.main:kwik_app.app"
        fastapi_app = f"{kwik_app}.app"
        # Keep reload setting from configuration (typically enabled in development)
    else:
        # Kwik instance input: use pre-configured FastAPI application
        fastapi_app = kwik_app.app
        # Disable reload for instantiated apps (cannot reload an already created object)
        reload = False

    # Select server based on environment configuration
    if settings.APP_ENV == "development":
        # Development mode: Use Uvicorn directly for simplicity and debugging
        uvicorn.run(
            fastapi_app,  # ASGI application (string path or callable)
            host=settings.BACKEND_HOST,  # Server host (default: localhost)
            port=settings.BACKEND_PORT,  # Server port (default: 8080)
            log_level=_UVICORN_LEVELS.get(settings.LOG_LEVEL, settings.LOG_LEVEL.lower()),  # Logging verbosity
            reload=reload,  # Hot-reload for development (file watching)
            http="httptools",  # Use httptools for better HTTP parsing performance
            proxy_headers=server_reads_proxy_headers,  # Handle X-Forwarded-* headers (reverse proxy support)
            forwarded_allow_ips=settings.FORWARDED_ALLOW_IPS,  # The proxies that are believed; None: uvicorn's variable
            workers=workers,  # Number of worker processes (usually 1 in development)
        )

    elif settings.APP_ENV == "production":
        # Production mode: Use Gunicorn with custom Uvicorn workers for better process management
        options = {
            # Server binding configuration (host:port format for Gunicorn)
            "bind": f"{settings.BACKEND_HOST}:{settings.BACKEND_PORT}",
            # Number of worker processes for handling concurrent requests
            "workers": workers,
            # Custom worker class with optimized Uvicorn configuration
            # (includes httptools, websockets, and proxy_headers automatically)
            "worker_class": "kwik.applications.uvicorn.KwikUvicornWorker",
            # Seconds a worker gets to stop before it is killed; KwikUvicornWorker ends
            # uvicorn's graceful shutdown a margin earlier so open streams are cancelled
            # and their cleanup runs.
            "graceful_timeout": settings.BACKEND_GRACEFUL_TIMEOUT,
            # Logging verbosity of gunicorn, which its workers take over
            "loglevel": _GUNICORN_LEVELS.get(settings.LOG_LEVEL, settings.LOG_LEVEL.lower()),
            # The proxies that its workers believe; None leaves it to gunicorn's variable, and "" is nobody
            "forwarded_allow_ips": settings.FORWARDED_ALLOW_IPS if server_reads_proxy_headers else "",
        }

        # Initialize and run Gunicorn application with custom configuration
        KwikGunicornApplication(fastapi_app, options).run()

    else:
        msg = f"Unsupported APP_ENV: {settings.APP_ENV}. Must be 'development' or 'production'."
        raise ValueError(msg)
