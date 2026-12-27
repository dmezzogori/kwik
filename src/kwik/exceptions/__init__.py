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
    NotSignedInError,
    OtherOriginError,
    RefreshTokenReusedError,
    SessionRevokedError,
)
from .base import (
    AccessDeniedError,
    BadRequestError,
    DuplicatedEntityError,
    EntityNotFoundError,
    FileTooLargeError,
    KwikError,
    NoAdministratorLeftError,
    TokenValidationError,
    TooManyRequestsError,
)
from .handler import (
    integrity_error_handler,
    kwik_exception_handler,
    operational_error_handler,
    pool_timeout_handler,
    stale_data_error_handler,
    value_error_handler,
)
from .users import AuthenticationFailedError, InactiveUserError, PasswordTooLongError, UserNotFoundError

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
    "NoAdministratorLeftError",
    "NotSignedInError",
    "OtherOriginError",
    "PasswordTooLongError",
    "RefreshTokenReusedError",
    "SessionRevokedError",
    "TokenValidationError",
    "TooManyRequestsError",
    "UserNotFoundError",
    "integrity_error_handler",
    "kwik_exception_handler",
    "operational_error_handler",
    "pool_timeout_handler",
    "stale_data_error_handler",
    "value_error_handler",
]
