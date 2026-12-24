"""
Exception handling package for kwik framework.

This package contains custom exception classes and exception handlers
for proper error handling throughout the kwik web framework.
"""

from __future__ import annotations

from .auth import (
    AuthSessionsNotConfiguredError,
    InvalidBearerTokenError,
    MissingBearerTokenError,
    SessionRevokedError,
)
from .base import (
    AccessDeniedError,
    BadRequestError,
    DuplicatedEntityError,
    EntityNotFoundError,
    FileTooLargeError,
    KwikError,
)
from .handler import (
    kwik_exception_handler,
    operational_error_handler,
    pool_timeout_handler,
    value_error_handler,
)
from .users import AuthenticationFailedError, InactiveUserError, UserNotFoundError

__all__ = [
    "AccessDeniedError",
    "AuthSessionsNotConfiguredError",
    "AuthenticationFailedError",
    "BadRequestError",
    "DuplicatedEntityError",
    "EntityNotFoundError",
    "FileTooLargeError",
    "InactiveUserError",
    "InvalidBearerTokenError",
    "KwikError",
    "MissingBearerTokenError",
    "SessionRevokedError",
    "UserNotFoundError",
    "kwik_exception_handler",
    "operational_error_handler",
    "pool_timeout_handler",
    "value_error_handler",
]
