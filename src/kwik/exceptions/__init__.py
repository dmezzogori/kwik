"""
Exception handling package for kwik framework.

This package contains custom exception classes and exception handlers
for proper error handling throughout the kwik web framework.
"""

from .answers import ErrorAnswer, answer_for, error_responses
from .auth import (
    AuthSessionsNotConfiguredError,
    InvalidBearerTokenError,
    LastLoginError,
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
    StoredFileNotFoundError,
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
from .users import (
    AuthenticationFailedError,
    InactiveUserError,
    PasswordAlreadySetError,
    PasswordTooLongError,
    UserNotFoundError,
)

__all__ = [
    "AccessDeniedError",
    "AuthSessionsNotConfiguredError",
    "AuthenticationFailedError",
    "BadRequestError",
    "DuplicatedEntityError",
    "EntityNotFoundError",
    "ErrorAnswer",
    "FileTooLargeError",
    "InactiveUserError",
    "InvalidBearerTokenError",
    "KwikError",
    "LastLoginError",
    "MissingBearerTokenError",
    "NoAdministratorLeftError",
    "NotSignedInError",
    "OtherOriginError",
    "PasswordAlreadySetError",
    "PasswordTooLongError",
    "RefreshTokenReusedError",
    "SessionRevokedError",
    "StoredFileNotFoundError",
    "TokenValidationError",
    "TooManyRequestsError",
    "UserNotFoundError",
    "answer_for",
    "error_responses",
    "integrity_error_handler",
    "kwik_exception_handler",
    "operational_error_handler",
    "pool_timeout_handler",
    "stale_data_error_handler",
    "value_error_handler",
]
