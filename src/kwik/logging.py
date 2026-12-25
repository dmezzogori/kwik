"""
Logging package for kwik framework.

This package provides simple, powerful logging functionality using loguru
for the kwik web framework. It offers easy configuration and usage
both internally and externally.

Examples:
    Internal usage (within kwik library):
        from kwik.logging import logger
        logger.info("Application started")
        logger.debug("Processing request")
        logger.error("Database connection failed")

    External usage (user applications):
        from kwik.logging import logger, configure_logging

        # Basic usage with default settings
        logger.info("User action completed")
        logger.warning("Low disk space")

        # Custom configuration
        configure_logging(level="DEBUG", colorize=False)
        logger.debug("Debug information")

        # Environment variable configuration
        # Set KWIK_LOG_LEVEL=DEBUG before running
        logger.debug("This will show if KWIK_LOG_LEVEL is DEBUG")

    Advanced configuration:
        from kwik.logging import configure_logging

        # Custom format and file logging
        configure_logging(
            level="INFO",
            format_string="{time} | {level} | {message}",
            rotation="1 week",
            retention="1 month"
        )

"""

import contextlib
import os
import sys
from typing import Literal

from loguru import logger as _logger

# Valid log levels
LOG_LEVELS = Literal["TRACE", "DEBUG", "INFO", "SUCCESS", "WARNING", "ERROR", "CRITICAL"]

# The time, the level, the module with its file and line, and the message
DEFAULT_FORMAT = "{time:YYYY-MM-DD HH:mm:ss.SSS} | {level: <8} | {name} [{file.name}:{line}] | {message}"

# Get log level from environment or default to INFO, which an empty variable stands for too, as in the settings
DEFAULT_LEVEL = (os.getenv("KWIK_LOG_LEVEL") or "INFO").upper()

# The handler that loguru adds when it is imported, unless LOGURU_AUTOINIT is one of these words. Then the first handler
# of the application has the number.
_LOGURU_HANDLER_ID = 0
_NO_LOGURU_HANDLER = frozenset({"0", "false", "no", "n", "nok", "off"})


def _remove_handler(handler_id: int) -> None:
    """Remove a handler, unless the application has removed it already."""
    with contextlib.suppress(ValueError):
        _logger.remove(handler_id)


# Only the default handler: the application may have added its own before it imported kwik.
if os.getenv("LOGURU_AUTOINIT", "").lower() not in _NO_LOGURU_HANDLER:
    _remove_handler(_LOGURU_HANDLER_ID)
# The handler of kwik, which `configure_logging` replaces.
_handler_id = _logger.add(
    sys.stderr,
    format=DEFAULT_FORMAT,
    level=DEFAULT_LEVEL,
    colorize=None,  # only on a terminal
    backtrace=True,
    # diagnose=True would write the values of local variables (passwords, tokens) into tracebacks.
    diagnose=False,
)

# Export the configured logger
logger = _logger


def configure_logging(
    level: LOG_LEVELS = "INFO",
    format_string: str | None = None,
    *,
    colorize: bool | None = None,
    diagnose: bool = False,
    **kwargs: object,
) -> None:
    """
    Configure the kwik logging system: replace the handler of kwik, and leave those that the application added.

    Args:
        level: Logging level (DEBUG, INFO, WARNING, ERROR, CRITICAL)
        format_string: Custom format string, uses default if None
        colorize: Colour the output; unless given, loguru does so where it finds a terminal that shows colours, and
            what goes to a file or a pipe has no escape sequences.
        diagnose: Annotate logged tracebacks with the values of local variables. Off by default
            because those values can be passwords and tokens; switch it on only for local debugging.
        **kwargs: Additional arguments passed to logger.add()

    """
    global _handler_id  # noqa: PLW0603 - the one handler of the process that is kwik's
    _remove_handler(_handler_id)

    # Use provided format or default
    fmt = format_string or DEFAULT_FORMAT

    _handler_id = _logger.add(
        sys.stderr,
        format=fmt,
        level=level,
        colorize=colorize,
        backtrace=True,
        diagnose=diagnose,
        **kwargs,
    )
