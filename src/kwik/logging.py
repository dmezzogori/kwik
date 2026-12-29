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

    The id of a request, in each of its lines where the application has the setting REQUEST_ID_HEADER:
        from kwik.logging import bind_request_id, current_request_id

        # In a request: hand the id to a task
        task_queue.send("export", request_id=current_request_id())

        # In the task
        with bind_request_id(request_id):
            logger.info("Export done")

"""

from __future__ import annotations

import contextlib
import logging
import os
import re
import sys
from contextvars import ContextVar
from typing import TYPE_CHECKING, Final, Literal, TypeGuard
from uuid import uuid4

from loguru import logger as _logger

if TYPE_CHECKING:
    from collections.abc import Callable, Generator

    from loguru import Record

# Valid log levels
LOG_LEVELS = Literal["TRACE", "DEBUG", "INFO", "SUCCESS", "WARNING", "ERROR", "CRITICAL"]

# The time, the level, the module with its file and line, and the message
DEFAULT_FORMAT = "{time:YYYY-MM-DD HH:mm:ss.SSS} | {level: <8} | {name} [{file.name}:{line}] | {message}"

# What a line has in the place of an id when it belongs to no request.
_NO_REQUEST_ID: Final = "-"
_REQUEST_ID: Final = re.compile(r"[A-Za-z0-9._-]{1,128}")
_bound_id: ContextVar[str | None] = ContextVar("kwik_request_id", default=None)

# The id as a field of a format, with its conversion and its format specification.
_REQUEST_ID_FIELD: Final = re.compile(r"\{extra\[request_id\](?:![ars])?(?::([^{}]*))?\}")
_FORMAT_WITH_ID: Final = DEFAULT_FORMAT.replace("{message}", "{extra[request_id]} | {message}")
# What loguru adds to a format that is a text, and not to what a function returns.
_END_OF_LINE: Final = "\n{exception}"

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


def _is_request_id(value: object) -> TypeGuard[str]:
    """Return whether a value can be the id of a request: it goes into the log and into a header as it is."""
    return isinstance(value, str) and _REQUEST_ID.fullmatch(value) is not None


def current_request_id() -> str | None:
    """
    Return the id of the request that is being answered, or None outside a request and where there are no ids.

    An application has them with the setting ``REQUEST_ID_HEADER``. Everything that a request runs finds its id here,
    also in a thread of `run_blocking`, in a stream, in a background task and in a callback of `after_commit`. A task
    of asyncio that is started in a request keeps the id when the request is over.

    A handler for `Exception` runs outside, where the id is ``request.state.request_id``.
    """
    return _bound_id.get()


@contextlib.contextmanager
def bind_request_id(value: str | None = None) -> Generator[str, None, None]:
    """
    Give what runs in the block an id, and every line that it logs with it.

    This is for a worker of tasks, whose lines then have the id of the request that has started the task: the request
    hands on `current_request_id()`, and the task binds it. Without a value, or with one that is not 1 to 128 letters,
    digits and ``-_.``, there is a new id.

    Parameters
    ----------
    value : str, optional
        The id.

    Returns
    -------
    AbstractContextManager[str]
        A context manager that gives the id.

    """
    request_id = value if _is_request_id(value) else uuid4().hex
    token = _bound_id.set(request_id)
    try:
        with _logger.contextualize(request_id=request_id):
            yield request_id
    finally:
        _bound_id.reset(token)


class RequestIdFilter(logging.Filter):
    """
    Give each record of the standard library the id of its request, so that a format can have ``%(request_id)s``.

    Add it to a handler: ``handler.addFilter(RequestIdFilter())``. Outside a request the id is ``-``.
    """

    def filter(self, record: logging.LogRecord) -> bool:
        """Set ``record.request_id``, and let every record through."""
        record.request_id = current_request_id() or _NO_REQUEST_ID
        return True


def _default_format(record: Record) -> str:
    """
    Return `DEFAULT_FORMAT`, with the id before the message in a line that belongs to a request.

    An application may have bound a ``request_id`` of its own before kwik had any. Its lines stay as they are.
    """
    has_id = current_request_id() is not None and "request_id" in record["extra"]
    return (_FORMAT_WITH_ID if has_id else DEFAULT_FORMAT) + _END_OF_LINE


def _make_format(text: str | None) -> str | Callable[[Record], str]:
    """
    Return what loguru is given for a format of the application, or for none.

    loguru loses a line whose format names what the line does not have. So a format with the id gets another one beside
    it, for the lines that belong to no request.
    """
    if not text:
        return _default_format
    outside = _REQUEST_ID_FIELD.sub(lambda field: format(_NO_REQUEST_ID, field[1] or ""), text)
    if outside == text:
        return text
    return lambda record: (text if "request_id" in record["extra"] else outside) + _END_OF_LINE


# Only the default handler: the application may have added its own before it imported kwik.
if os.getenv("LOGURU_AUTOINIT", "").lower() not in _NO_LOGURU_HANDLER:
    _remove_handler(_LOGURU_HANDLER_ID)
# The handler of kwik, which `configure_logging` replaces.
_handler_id = _logger.add(
    sys.stderr,
    format=_make_format(None),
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
        format_string: Custom format string, uses default if None. `{extra[request_id]}` in it is the id of the
            request, and `-` outside.
        colorize: Colour the output; unless given, loguru does so where it finds a terminal that shows colours, and
            what goes to a file or a pipe has no escape sequences.
        diagnose: Annotate logged tracebacks with the values of local variables. Off by default
            because those values can be passwords and tokens; switch it on only for local debugging.
        **kwargs: Additional arguments passed to logger.add()

    """
    global _handler_id  # noqa: PLW0603 - the one handler of the process that is kwik's
    _remove_handler(_handler_id)

    _handler_id = _logger.add(
        sys.stderr,
        format=_make_format(format_string),
        level=level,
        colorize=colorize,
        backtrace=True,
        diagnose=diagnose,
        **kwargs,
    )
