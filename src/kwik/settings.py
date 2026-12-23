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
    AliasChoices,
    AliasPath,
    AnyHttpUrl,
    EmailStr,
    Field,
    NonNegativeInt,
    PositiveFloat,
    PositiveInt,
    SecretStr,
    ValidationInfo,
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


# The default of a field whose value kwik derives when nobody gives one, neither an input nor a class of settings. A
# validator puts a value in its place, so no reader of the settings finds it.
_NOT_GIVEN: Final[Any] = None

_ACCESS_TOKEN_MINUTES: Final[int] = 10_080  # 7 days
_SESSION_ACCESS_TOKEN_MINUTES: Final[int] = 15

_DATABASE_PARTS: Final[tuple[str, ...]] = tuple(
    f"POSTGRES_{part}" for part in ("USER", "PASSWORD", "SERVER", "PORT", "DB")
)


def _derive(settings: BaseSettings, name: str, value: object) -> None:
    """Set a field to the value that kwik derives for it, also when the class of the settings is frozen."""
    object.__setattr__(settings, name, value)


def _input_keys(cls: type[BaseSettings], name: str) -> list[str | int]:
    """Return the keys under which the input of a class of settings can have the value of a field, an alias first."""
    alias = cls.model_fields[name].validation_alias
    choices = alias.choices if isinstance(alias, AliasChoices) else [alias or name]
    return [*(choice.path[0] if isinstance(choice, AliasPath) else choice for choice in choices), name]


def _plain(value: object) -> object:
    """Return the value of a field that a subclass may have declared as a `SecretStr`."""
    return value.get_secret_value() if isinstance(value, SecretStr) else value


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

    BACKEND_WORKERS: NonNegativeInt = 1  # 0 means 1
    # Seconds gunicorn waits for a worker to stop before killing it; uvicorn's own
    # graceful shutdown is derived from it (KwikUvicornWorker).
    BACKEND_GRACEFUL_TIMEOUT: PositiveInt = 30
    # On in development unless given; always off in production and with several workers.
    HOTRELOAD: bool = Field(default=_NOT_GIVEN, validate_default=False)
    LOG_LEVEL: LOG_LEVELS = "INFO"

    @field_validator("BACKEND_WORKERS")
    @classmethod
    def get_number_of_workers(cls, v: int) -> int:
        """Return the number of workers to start, which is at least one."""
        return v or 1

    @model_validator(mode="after")
    def resolve_hotreload(self) -> Self:
        """Turn HOTRELOAD off with several workers or outside development, and on otherwise unless it is given."""
        if self.BACKEND_WORKERS > 1 or self.APP_ENV != "development":
            _derive(self, "HOTRELOAD", value=False)
        elif self.HOTRELOAD is _NOT_GIVEN:
            _derive(self, "HOTRELOAD", value=True)
        return self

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
    # How long an access token without an auth session lives; 7 days unless given.
    ACCESS_TOKEN_EXPIRE_MINUTES: PositiveInt = Field(default=_NOT_GIVEN, validate_default=False)
    # The same for a token of an auth session, which a refresh renews. Unless given it is the value given for
    # ACCESS_TOKEN_EXPIRE_MINUTES, and 15 if that is not given either.
    SESSION_ACCESS_TOKEN_EXPIRE_MINUTES: PositiveInt = Field(default=_NOT_GIVEN, validate_default=False)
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
    # Built from the five fields above that name the database, unless it is given; see `choose_database`.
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
    def choose_database(cls, data: object) -> object:
        """
        Decide between the URI and the POSTGRES_* fields that name the database.

        A URI that is given wins, then such a field that is given, then a URI that is the default of the class, then the
        defaults of the fields. So the environment always wins over a class. An empty URI asks for the built one.
        """
        name = "SQLALCHEMY_DATABASE_URI"
        keys = _input_keys(cls, name)
        if not isinstance(data, dict) or any(data.get(key) for key in keys):
            return data
        field = cls.model_fields[name]
        has_default = not field.is_required() and (field.default_factory is not None or bool(field.default))
        has_part = any(key in data for part in _DATABASE_PARTS for key in _input_keys(cls, part))
        # Asked for in the input, since a class can leave its defaults without validation.
        return {**data, keys[0]: ""} if has_part or not has_default else data

    @field_validator("SQLALCHEMY_DATABASE_URI", mode="before")
    @classmethod
    def build_database_uri(cls, v: object, info: ValidationInfo) -> object:
        """Build the URI from the POSTGRES_* fields, whatever gave them their values, where it is empty."""
        if v or not info.data.keys() >= set(_DATABASE_PARTS):
            # A part is missing when its own validation has failed, which is reported then.
            return v
        user, password, server, port, database = (_plain(info.data[part]) for part in _DATABASE_PARTS)
        address = f"{server}:{port}" if port else server
        return f"postgresql+psycopg://{user}:{password}@{address}/{database}"

    @model_validator(mode="after")
    def switch_debug_off_in_production(self) -> Self:
        """Keep tracebacks out of the responses in production, whatever gives DEBUG its value."""
        if self.APP_ENV != "development":
            _derive(self, "DEBUG", value=False)
        return self

    @model_validator(mode="after")
    def resolve_expose_docs(self) -> Self:
        """Unless set (by input or by a subclass default), only development serves the API documentation."""
        if self.EXPOSE_DOCS is None:
            _derive(self, "EXPOSE_DOCS", value=self.APP_ENV == "development")
        return self

    @model_validator(mode="after")
    def resolve_token_lifetimes(self) -> Self:
        """Give the two lifetimes of access tokens their values; that of a session takes the other one if given."""
        lifetime = self.ACCESS_TOKEN_EXPIRE_MINUTES
        is_given = lifetime is not _NOT_GIVEN
        if self.SESSION_ACCESS_TOKEN_EXPIRE_MINUTES is _NOT_GIVEN:
            minutes = lifetime if is_given else _SESSION_ACCESS_TOKEN_MINUTES
            _derive(self, "SESSION_ACCESS_TOKEN_EXPIRE_MINUTES", minutes)
        if not is_given:
            _derive(self, "ACCESS_TOKEN_EXPIRE_MINUTES", _ACCESS_TOKEN_MINUTES)
        return self

    @model_validator(mode="after")
    def check_secret_key(self) -> Self:
        """
        Require a configured SECRET_KEY of sufficient length in production.

        Development only warns about a short key, and may run on the generated one, with a warning when there are
        several workers.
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
        elif self.SECRET_KEY == _GENERATED_SECRET_KEY and self.BACKEND_WORKERS > 1:
            logger.warning(
                f"SECRET_KEY is not set, so each of the {self.BACKEND_WORKERS} workers generates its own and refuses "
                "the tokens of the others: set KWIK_SECRET_KEY",
            )
        return self

    model_config = _KWIK_SETTINGS_CONFIG


REDACTED = "**********"
_SECRET_NAME_PARTS = (
    "PASS",
    "PWD",
    "TOKEN",
    "JWT",
    "DSN",
    "SECRET",
    "KEY",
    "CREDENTIAL",
    "PRIVATE",
    "AUTH",
    "SALT",
    "WEBHOOK",
)
# The credentials of a URL: a password after the name of a user, which stays, or a name alone, which is then the secret.
_URL_CREDENTIALS = re.compile(r"([A-Za-z][\w+.-]*://)(?:([^:@/?#]*:)(?!@).+|[^@/?#]+)@")


def _redact_value(name: str, value: object) -> object:
    """Return the value to log for one setting, hiding secrets."""
    if value is None or isinstance(value, (bool, int, float)):
        return value
    if isinstance(value, SecretStr):
        return REDACTED
    if isinstance(value, dict):
        return {key: _redact_value(str(key), item) for key, item in value.items()}
    if isinstance(value, (list, tuple, set, frozenset)):
        return [_redact_value(name, item) for item in value]
    if any(part in name.upper() for part in _SECRET_NAME_PARTS):
        return REDACTED
    # The URL types of pydantic are no strings, and show their password too.
    text = str(value)
    redacted = _URL_CREDENTIALS.sub(rf"\g<1>\g<2>{REDACTED}@", text)
    return value if redacted == text else redacted


def redacted_settings_dump(settings: BaseKwikSettings) -> dict[str, object]:
    """
    Return ``settings.model_dump()`` with secrets replaced by ``**********``.

    Redacted are ``SecretStr`` values, the values of fields whose name contains ``PASS``, ``PWD``, ``TOKEN``, ``JWT``,
    ``DSN``, ``SECRET``, ``KEY``, ``CREDENTIAL``, ``PRIVATE``, ``AUTH``, ``SALT`` or ``WEBHOOK`` (case-insensitive), and
    the credentials in URLs: the password, or the name of the user where there is no password. The rule is applied
    inside nested dictionaries (by their own keys), lists and sets. Numbers and booleans are left as they are.
    Subclasses inherit the rule. Declare a secret with another name as a ``SecretStr``.
    """
    return {name: _redact_value(name, value) for name, value in settings.model_dump().items()}
