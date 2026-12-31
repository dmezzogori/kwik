"""
Kwik CLI entry point module.

This module provides the command `kwik`, which starts a server. `kwik --help` prints its usage.

1. Default mode (no arguments):
   - Creates a Kwik application with default settings (BaseKwikSettings)
   - Uses the standard API router from kwik.api.api
   - Ideal for quick development and testing

2. Custom application mode (with an argument):
   - Accepts "<module>:<name>" as its argument
   - The module must contain a Kwik object of that name, not the FastAPI application in its .app
   - The module is one of the current directory or of an installed package
   - Useful for running custom applications built with Kwik

Usage Examples:
    # Run with default settings (development server on localhost:8080)
    $ kwik

    # Run an application of the current directory or of an installed package
    $ kwik myproject.main:kwik_app

    # Print the usage, or the version of kwik
    $ kwik --help
    $ kwik --version

    # The custom module should have structure like:
    # myproject/main.py:
    #   kwik_app = Kwik(settings=BaseKwikSettings(), api_router=api_router)
"""

import argparse
import sys
from importlib.metadata import version
from pathlib import Path

from kwik import Kwik, run
from kwik.api.api import api_router
from kwik.settings import BaseKwikSettings


def _application_argument() -> str | None:
    """Return the application named on the command line, if any. Options, and what is unknown, end the process here."""
    parser = argparse.ArgumentParser(
        prog="kwik",
        description="Start a server: uvicorn in development, gunicorn when KWIK_APP_ENV is production.",
        epilog="The settings come from the environment, such as KWIK_BACKEND_HOST and KWIK_BACKEND_PORT.",
        allow_abbrev=False,
    )
    parser.add_argument(
        "application",
        nargs="?",
        metavar="<module>:<name>",
        help="the Kwik object to serve, as myproject.main:kwik_app, from the current directory or an installed "
        "package; without it, an application with kwik's own routes",
    )
    parser.add_argument("--version", action="store_true", help="show the version of kwik and exit")
    arguments = parser.parse_args()
    if arguments.version:
        # Looked up only here: a source tree that is not installed has no version, and starts all the same.
        sys.stdout.write(f"{parser.prog} {version('kwik')}\n")
        parser.exit()
    return arguments.application


def main() -> None:
    """
    Entry point for the Kwik CLI application.

    This function handles command-line arguments and determines how to run the application:

    - No arguments: Creates and runs a default Kwik application with BaseKwikSettings
      and the standard API router. This is the typical development workflow.

    - With an argument: Passes it to the run() function. It has the form "<module>:<name>",
      where the name is that of a Kwik object in the module. The module may be one of the current directory.

    The run() function will automatically choose the appropriate server (uvicorn for
    development, gunicorn for production) based on the APP_ENV setting.

    Raises:
        SystemExit: After `--help` and `--version`, for arguments that the command does not know, or if there are
            issues with the provided module path or application setup.

    """
    application = _application_argument()
    if application is None:
        # Default mode: no command-line arguments provided
        # The application is kwik's own here, and so are its models. That of a project has its own or imports these, so
        # nothing is imported for it
        from kwik.models.plain import ApiKey, Permission, Role, User  # noqa: F401, PLC0415

        # Create default settings with development configuration
        settings = BaseKwikSettings()

        # Initialize Kwik application with default settings and standard API router
        kwik_app = Kwik(settings=settings, api_router=api_router)
        # Run the application (uvicorn will be used in development mode)
        run(kwik_app)
    else:
        # Custom application mode: the argument is "<module>:<name>" of a Kwik object
        # The server imports the module and serves the object's 'app' attribute
        # The path of an installed script begins with the directory of the script, that of `python -m` with this one
        sys.path.insert(0, str(Path.cwd()))
        run(application)


if __name__ == "__main__":
    main()
