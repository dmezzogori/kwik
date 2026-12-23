"""
Simplified and opinionated configuration system for Kwik framework.

This module provides a simple settings system that loads configuration from environment variables.
"""

from __future__ import annotations

import json
import re
import secrets
from typing import Annotated, Any, Final, Literal, Self

from pydantic import (
    AnyHttpUrl,
    EmailStr,
    Field,
    NonNegativeInt,
    PositiveFloat,
    PositiveInt,
    SecretStr,
    field_validator,
    model_validator,
)
from pydantic_settings import BaseSettings, NoDecode, SettingsConfigDict

from kwik.core import BCRYPT_MAX_PASSWORD_BYTES, DEFAULT_PASSWORD_MIN_LENGTH
from kwik.logging import LOG_LEVELS, logger

# Used when no SECRET_KEY is configured. It differs in every process, so it only suits a
# single development process: tokens die on restart and are not shared between workers.
_GENERATED_SECRET_KEY: Final[str] = secrets.token_urlsafe(32)

SECRET_KEY_MIN_BYTES: Final[int] = 32
"""Shortest SECRET_KEY accepted in production: HS256 needs a key of at least 256 bits (RFC 7518)."""


_KWIK_SETTINGS_CONFIG: Final = SettingsConfigDict(
    case_sensitive=True,
    # Allow extra fields to prevent validation errors from environment variables
    # that aren't defined as settings fields
    extra="allow",
    env_prefix="KWIK_",
    env_ignore_empty=True,
)


class ServerSettings(BaseSettings):
    """
    Settings that `kwik.run` needs to start the server.

    They need no secret key, so the server starts in production even when the application's own
    settings read the key from a source these do not see, such as a secrets directory.
    `BaseKwikSettings` includes these fields.
    """

    APP_ENV: Literal["production", "development"] = "development"
    BACKEND_HOST: str = "localhost"
    BACKEND_PORT: int = 8080

    BACKEND_WORKERS: int = 1
    # Seconds gunicorn waits for a worker to stop before killing it; uvicorn's own
    # graceful shutdown is derived from it (KwikUvicornWorker).
    BACKEND_GRACEFUL_TIMEOUT: PositiveInt = 30
    HOTRELOAD: bool = False
    LOG_LEVEL: LOG_LEVELS = "INFO"

    @field_validator("BACKEND_WORKERS", mode="before")
    @classmethod
    def get_number_of_workers(cls, v: str | int) -> int:
        """Get the number of workers to use in Uvicorn."""
        if isinstance(v, str):
            v = int(v) if v.isdigit() else 1
        if v:
            return v
        return 1

    @model_validator(mode="before")
    @classmethod
    def derive_hotreload(cls, values: dict[str, Any]) -> dict[str, Any]:
        """Turn HOTRELOAD off with several workers or outside development, and on when unset otherwise."""
        backend_workers = values.get("BACKEND_WORKERS", 1)
        # Convert to int if it's a string
        if isinstance(backend_workers, str):
            backend_workers = int(backend_workers) if backend_workers.isdigit() else 1
        app_env = values.get("APP_ENV", "development")
        hotreload = values.get("HOTRELOAD")

        if backend_workers > 1 or app_env != "development":
            values["HOTRELOAD"] = False
        elif hotreload is None:
            values["HOTRELOAD"] = True

        return values

    model_config = _KWIK_SETTINGS_CONFIG


class UploadSettings(BaseSettings):
    """
    Settings that `kwik.utils.files.store_file` needs to store a file.

    They need no secret key. `BaseKwikSettings` includes these fields.
    """

    UPLOADS_DIR: str = "./uploads"
    # Largest file `kwik.utils.files.store_file` accepts, in bytes (100 MiB); 0 accepts any size.
    UPLOADS_MAX_BYTES: NonNegativeInt = 104_857_600

    model_config = _KWIK_SETTINGS_CONFIG


class BaseKwikSettings(ServerSettings, UploadSettings):
    """
    The settings of a kwik application; derive a class from it to add settings of your own.

    The server fields come from `ServerSettings` and the upload fields from `UploadSettings`.
    """

    # Framework core settings (APP_ENV, BACKEND_HOST and BACKEND_PORT come from ServerSettings)
    API_V1_STR: str = "/api/v1"
    PROTOCOL: str = "http"

    # Security settings
    # Required in production, at least SECRET_KEY_MIN_BYTES bytes; generated per process otherwise.
    SECRET_KEY: str = _GENERATED_SECRET_KEY
    ACCESS_TOKEN_EXPIRE_MINUTES: int = 10_080  # 7 days
    REFRESH_TOKEN_EXPIRE_MINUTES: PositiveInt = 43_200  # 30 days
    # Seconds during which a just-rotated refresh token is still accepted (lost-response retries).
    REFRESH_REUSE_GRACE_SECONDS: NonNegativeInt = 30
    # A JSON list or a comma-separated string; NoDecode hands the raw value to the validator.
    BACKEND_CORS_ORIGINS: Annotated[list[AnyHttpUrl], NoDecode] = []
    # Refuse to act on an account, or to change who holds what, beyond the caller's own permissions:
    # impersonation, admin password reset, user update; assigning, activating, deactivating, renaming
    # and emptying a role; renaming and deleting a permission.
    PRIVILEGE_ESCALATION_GUARD: bool = True
    # Largest `limit` a list endpoint accepts.
    PAGINATION_MAX_LIMIT: PositiveInt = 1000

    # Server settings (BACKEND_WORKERS, BACKEND_GRACEFUL_TIMEOUT, HOTRELOAD and LOG_LEVEL come from ServerSettings)
    # Tracebacks in error responses. Off unless set, and always off in production.
    DEBUG: bool = False
    # Serve /docs, /redoc and the OpenAPI document. Defaults to on in development, off in production.
    EXPOSE_DOCS: bool | None = None

    # Database settings
    POSTGRES_SERVER: str = "db"
    POSTGRES_USER: str = "postgres"
    POSTGRES_PASSWORD: str = "root"  # noqa: S105
    POSTGRES_DB: str = "db"
    POSTGRES_PORT: str = "5432"
    POSTGRES_MAX_CONNECTIONS: int = 100
    # Connection pool, per worker process: see the handbook's "Database connection pool".
    POSTGRES_POOL_SIZE: PositiveInt = 10  # connections kept open
    POSTGRES_MAX_OVERFLOW: NonNegativeInt = 20  # extra connections opened under load
    POSTGRES_POOL_TIMEOUT: PositiveFloat = 10.0  # seconds a checkout waits before failing
    # Leave the values of a row (e-mail addresses, password hashes) out of the errors of the database, which are logged.
    POSTGRES_HIDE_PARAMETERS: bool = True
    SQLALCHEMY_DATABASE_URI: str = ""

    # Project settings
    PROJECT_NAME: str = "kwik"

    # File upload settings (UPLOADS_DIR, UPLOADS_MAX_BYTES) come from UploadSettings

    # User settings
    FIRST_SUPERUSER: EmailStr = "admin@example.com"
    FIRST_SUPERUSER_PASSWORD: str = "admin"  # noqa: S105
    # Minimum characters of a new password (create, change, reset). Seeds created from
    # configuration, like the first superuser, bypass it; see kwik.schemas.NewPassword.
    PASSWORD_MIN_LENGTH: int = Field(default=DEFAULT_PASSWORD_MIN_LENGTH, ge=1, le=BCRYPT_MAX_PASSWORD_BYTES)

    @field_validator("BACKEND_CORS_ORIGINS", mode="before")
    @classmethod
    def assemble_cors_origins(cls, v: str | list[str]) -> list[str] | str:
        """Parse CORS origins from a JSON list or a comma-separated string, or return a list as-is."""
        if isinstance(v, str):
            if v.strip().startswith("["):
                return json.loads(v)
            return [i.strip() for i in v.split(",") if i.strip()]
        if isinstance(v, list):
            return v
        raise ValueError(v)

    @model_validator(mode="before")
    @classmethod
    def validate_interdependent_fields(cls, values: dict[str, Any]) -> dict[str, Any]:
        """Validate fields that depend on other fields (HOTRELOAD is derived by ServerSettings)."""
        app_env = values.get("APP_ENV", "development")

        # Handle DEBUG: opt-in, and never in production
        if app_env != "development":
            values["DEBUG"] = False

        # Handle DATABASE_URI
        db_uri = values.get("SQLALCHEMY_DATABASE_URI")
        if not isinstance(db_uri, str) or not db_uri:
            # Build from components
            port = values.get("POSTGRES_PORT", "5432")
            user = values.get("POSTGRES_USER", "postgres")
            password = values.get("POSTGRES_PASSWORD", "root")
            host = values.get("POSTGRES_SERVER", "db")
            db_name = values.get("POSTGRES_DB", "db")

            # Build PostgreSQL connection string
            port_str = f":{port}" if port else ""
            values["SQLALCHEMY_DATABASE_URI"] = f"postgresql+psycopg://{user}:{password}@{host}{port_str}/{db_name}"

        return values

    @model_validator(mode="after")
    def resolve_expose_docs(self) -> Self:
        """Unless set (by input or by a subclass default), only development serves the API documentation."""
        if self.EXPOSE_DOCS is None:
            self.EXPOSE_DOCS = self.APP_ENV == "development"
        return self

    @model_validator(mode="after")
    def check_secret_key(self) -> Self:
        """
        Require a configured SECRET_KEY of sufficient length in production.

        Development only warns about a short key, and may run on the generated one.
        """
        key_bytes = len(self.SECRET_KEY.encode("utf-8"))
        if self.APP_ENV == "production":
            if self.SECRET_KEY == _GENERATED_SECRET_KEY:
                msg = "SECRET_KEY must be set in production (KWIK_SECRET_KEY)"
                raise ValueError(msg)
            if key_bytes < SECRET_KEY_MIN_BYTES:
                msg = f"SECRET_KEY must be at least {SECRET_KEY_MIN_BYTES} bytes in production (got {key_bytes})"
                raise ValueError(msg)
        elif key_bytes < SECRET_KEY_MIN_BYTES:
            logger.warning(
                f"SECRET_KEY is {key_bytes} bytes; production requires at least {SECRET_KEY_MIN_BYTES}",
            )
        return self

    model_config = _KWIK_SETTINGS_CONFIG


REDACTED = "**********"
_SECRET_NAME_PARTS = ("PASS", "TOKEN", "DSN", "SECRET", "KEY", "CREDENTIAL", "PRIVATE")
_URL_CREDENTIALS = re.compile(r"^([A-Za-z][\w+.-]*://[^:@/]*:).+@")


def _redact_value(name: str, value: object) -> object:
    """Return the value to log for one setting, hiding secrets."""
    if isinstance(value, SecretStr):
        return REDACTED
    if isinstance(value, str):
        if any(part in name.upper() for part in _SECRET_NAME_PARTS):
            return REDACTED
        return _URL_CREDENTIALS.sub(rf"\g<1>{REDACTED}@", value)
    if isinstance(value, dict):
        return {key: _redact_value(str(key), item) for key, item in value.items()}
    if isinstance(value, (list, tuple)):
        return [_redact_value(name, item) for item in value]
    return value


def redacted_settings_dump(settings: BaseKwikSettings) -> dict[str, object]:
    """
    Return ``settings.model_dump()`` with secrets replaced by ``**********``.

    Redacted are ``SecretStr`` values, ``str`` values of fields whose name contains ``PASS``, ``TOKEN``,
    ``DSN``, ``SECRET``, ``KEY``, ``CREDENTIAL`` or ``PRIVATE`` (case-insensitive), and the password of
    ``str`` values that are URLs with credentials. The rule is applied inside nested dictionaries (by
    their own keys) and lists. Numbers and booleans are left as they are. Subclasses inherit the rule.
    """
    return {name: _redact_value(name, value) for name, value in settings.model_dump().items()}
