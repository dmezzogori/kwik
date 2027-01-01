"""
Simplified and opinionated configuration system for Kwik framework.

This module provides a simple settings system that loads configuration from environment variables.
"""

import copy
import json
import re
import secrets
from http.cookies import CookieError, SimpleCookie
from threading import RLock
from typing import TYPE_CHECKING, Annotated, Any, ClassVar, Final, Literal, Self, SupportsIndex, cast
from urllib.parse import quote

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
from pydantic_core import PydanticUndefined
from pydantic_settings import BaseSettings, InitSettingsSource, NoDecode, SettingsConfigDict

from kwik._callables import describe_callable
from kwik._parts import PARTS, Part, _caller, _HandsOn, handle_of
from kwik._state import running, running_now
from kwik.core import BCRYPT_MAX_PASSWORD_BYTES, DEFAULT_PASSWORD_MIN_LENGTH
from kwik.logging import LOG_LEVELS, logger

if TYPE_CHECKING:
    from collections.abc import Callable, Iterator

    from kwik._state import Running

# Used when no SECRET_KEY is configured. It differs in every process, so it only suits a
# single development process: tokens die on restart and are not shared between workers.
_GENERATED_SECRET_KEY: Final[str] = secrets.token_urlsafe(32)

SECRET_KEY_MIN_BYTES: Final[int] = 32
"""Shortest SECRET_KEY accepted in production: HS256 needs a key of at least 256 bits (RFC 7518)."""


_DATABASE_URI: Final = "SQLALCHEMY_DATABASE_URI"
_DATABASE_PARTS: Final[tuple[str, ...]] = tuple(
    f"POSTGRES_{part}" for part in ("USER", "PASSWORD", "SERVER", "PORT", "DB")
)


def _derive(settings: BaseSettings, name: str, value: object) -> None:
    """Set a field to the value that kwik derives for it, also when the class of the settings is frozen."""
    object.__setattr__(settings, name, value)


def _input_paths(cls: type[BaseSettings], name: str) -> list[AliasPath]:
    """Return where the input of a class of settings can have the value of a field: its aliases, or its name."""
    alias = None if cls.model_config.get("validate_by_alias") is False else cls.model_fields[name].validation_alias
    choices = alias.choices if isinstance(alias, AliasChoices) else [alias or name]
    return [choice if isinstance(choice, AliasPath) else AliasPath(choice) for choice in choices]


def _find_input(cls: type[BaseSettings], name: str, data: dict[str, object]) -> object:
    """Return the value that the input has for a field, or `PydanticUndefined`."""
    paths = _input_paths(cls, name)
    if cls.model_config.get("validate_by_name") or cls.model_config.get("populate_by_name"):
        paths.append(AliasPath(name))
    values = (path.search_dict_for_path(data) for path in paths)
    return next((value for value in values if value is not PydanticUndefined), PydanticUndefined)


def _with_input(data: dict[str, object], path: list[str | int], value: object) -> dict[str, object] | None:
    """Return a copy of the input that has a value at a path, or None where that is a place in a list."""
    key, *rest = path
    if not rest:
        return None if isinstance(key, int) else {**data, key: value}
    inner = data.get(key, {})
    changed = _with_input(inner, rest, value) if isinstance(inner, dict) else None
    return None if changed is None else {**data, key: changed}


def _has_database_part(cls: type[BaseSettings], data: dict[str, object]) -> bool:
    """Tell whether the input has one of the fields that name the database. A constant of the class is no field."""
    parts = cls.model_fields.keys() & set(_DATABASE_PARTS)
    return any(_find_input(cls, part, data) is not PydanticUndefined for part in parts)


def _with_empty_uri(cls: type[BaseSettings], data: dict[str, object]) -> dict[str, object]:
    """Return a copy of the input that asks for the built URI, or the input where no name of the field can say so."""
    inputs = (_with_input(data, path.path, "") for path in _input_paths(cls, _DATABASE_URI))
    return next((changed for changed in inputs if changed is not None), data)


def _plain(value: object) -> object:
    """Return the value of a field that a subclass may have declared as a `SecretStr`."""
    return value.get_secret_value() if isinstance(value, SecretStr) else value


def _uri_part(value: object, ends: str) -> str:
    """
    Return the user or the password as a part of the URI: as it is, or encoded as a whole if a character would end it.

    SQLAlchemy ends the part at each of the characters `ends`, and decodes it. So a value without one of them may be
    percent-encoded already.
    """
    text = str(value)
    return quote(text, safe="") if any(end in text for end in ends) else text


_KWIK_SETTINGS_CONFIG: Final = SettingsConfigDict(
    case_sensitive=True,
    # Allow extra fields to prevent validation errors from environment variables
    # that aren't defined as settings fields
    extra="allow",
    env_prefix="KWIK_",
    env_ignore_empty=True,
    # A refused configuration stops the start with an error in the log, where the values would be read.
    hide_input_in_errors=True,
)


# A browser keeps a cookie with one of these in front of its name only if it is `Secure`, among other things.
_COOKIE_PREFIX: Final = re.compile(r"^__(?:Host|Secure|Http)-", re.IGNORECASE)

_HEADER_NAME: Final = re.compile(r"[A-Za-z0-9-]+")
_HEADER_VALUE: Final = re.compile(r"[ -~]+")


def _check_cookie_name(name: str) -> None:
    """Raise `ValueError` for a name that a cookie cannot have, with its prefix or without."""
    try:
        SimpleCookie({_COOKIE_PREFIX.sub("", name, count=1): ""})
    except CookieError:
        msg = f"a cookie cannot have the name {name!r}"
        raise ValueError(msg) from None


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
    # Always off in production and with several workers.
    HOTRELOAD: bool = True
    LOG_LEVEL: LOG_LEVELS = "INFO"
    # The proxies whose X-Forwarded-For and X-Forwarded-Proto are believed: addresses or networks, separated by commas,
    # or `*` for everybody. Without it the server goes by its own variable FORWARDED_ALLOW_IPS, whose default is this
    # host, and the application believes this host.
    FORWARDED_ALLOW_IPS: str | None = None
    # Off, nobody is believed: the client of a request is whoever has opened the connection.
    PROXY_HEADERS: bool = True
    # How many proxies stand in front, in place of their addresses. The headers are then believed from a private
    # address, or from those above where they are set, and the client is the entry that the outermost proxy has added.
    PROXY_COUNT: PositiveInt | None = None

    @field_validator("LOG_LEVEL", mode="before")
    @classmethod
    def write_level_in_capitals(cls, v: object) -> object:
        """Take the level in lower case too, as the log does, which reads the same variable."""
        return v.upper() if isinstance(v, str) else v

    @field_validator("BACKEND_WORKERS")
    @classmethod
    def get_number_of_workers(cls, v: int) -> int:
        """Return the number of workers to start, which is at least one."""
        return v or 1

    @model_validator(mode="after")
    def resolve_hotreload(self) -> Self:
        """Turn HOTRELOAD off with several workers or outside development."""
        if self.BACKEND_WORKERS > 1 or self.APP_ENV != "development":
            _derive(self, "HOTRELOAD", value=False)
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
    # Off, a proxy in front has to compress the responses. Kwik does it on the processor of the worker.
    RESPONSE_COMPRESSION: bool = True
    # The header with the id of a request, as `X-Request-ID`. Without it, or with `off`, requests have no id.
    REQUEST_ID_HEADER: str | None = None
    # The largest body of a request, in bytes; a route or a router may have a `max_body_size` of its own. Without it, or
    # with `off`, there is no limit but those of the proxy and of `store_file`.
    REQUEST_MAX_BYTES: PositiveInt | None = None
    # After how many seconds without an answer of the event loop the log says which line blocks it. Without it, or with
    # `off`, nobody looks.
    EVENT_LOOP_STALL_SECONDS: PositiveFloat | None = None
    # The `Cache-Control` of each answer below `API_V1_STR` that has none, as `no-store`. Without it, or with `off`,
    # there is none.
    API_CACHE_CONTROL: str | None = None
    # Whether the answer to an error has its `code` beside the `detail`.
    ERROR_CODES: bool = False
    # Whether the rows that a request writes keep who is signed in, where the code does not say it.
    RECORD_AUDIT_USER: bool = False

    # Security settings
    # Required in production, at least SECRET_KEY_MIN_BYTES bytes; generated per process otherwise.
    # A subclass may declare this one, the passwords and the URI of the database as `SecretStr`.
    SECRET_KEY: str = _GENERATED_SECRET_KEY
    # How long an access token lives: one without an auth session, and one of a session, which a refresh renews.
    ACCESS_TOKEN_EXPIRE_MINUTES: PositiveInt = 10_080  # 7 days
    SESSION_ACCESS_TOKEN_EXPIRE_MINUTES: PositiveInt = 15
    REFRESH_TOKEN_EXPIRE_MINUTES: PositiveInt = 43_200  # 30 days
    # Seconds during which a just-rotated refresh token is still accepted (lost-response retries).
    REFRESH_REUSE_GRACE_SECONDS: NonNegativeInt = 30
    # How long the token of `kwik.security.generate_password_reset_token` works, and that of `crud_users.invite`: say
    # the same in the mail with the link.
    PASSWORD_RESET_TOKEN_EXPIRE_MINUTES: PositiveInt = 2880  # 48 hours
    # The name of a cookie for the refresh token, which is then in no body any more. Without a name it is in the body.
    REFRESH_TOKEN_COOKIE: str | None = None
    # Off, the cookies of kwik go over plain http too, and lose a prefix as `__Host-`: for a development without https.
    COOKIE_SECURE: bool = True
    # A JSON list or a comma-separated string; NoDecode hands the raw value to the validator.
    BACKEND_CORS_ORIGINS: Annotated[list[AnyHttpUrl], NoDecode] = []
    # What a page of these origins may send, and which headers of the response it can read besides the usual ones: by
    # default those that kwik sends. Written as the origins are.
    BACKEND_CORS_ALLOW_METHODS: Annotated[list[str], NoDecode] = ["*"]
    BACKEND_CORS_ALLOW_HEADERS: Annotated[list[str], NoDecode] = ["*"]
    BACKEND_CORS_EXPOSE_HEADERS: Annotated[list[str], NoDecode] = [
        "content-disposition",
        "retry-after",
        "www-authenticate",
    ]
    # Refuse to act on an account, or to change who holds what, beyond the caller's own permissions:
    # impersonation, admin password reset, user update; assigning, activating, deactivating, renaming
    # and emptying a role; deleting a permission. Refuse too what would leave no administrator, and to
    # deactivate one's own account. Off, the routes ask only for their permissions.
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
    # Built from the five fields above that name the database, unless it is given. The first of these that is there
    # counts: the URI as an argument, one of the five as an argument, the URI from the environment or another source,
    # one of the five from there, a URI that is the default of the class, the defaults of the five. An empty URI asks
    # for the built one. See `__init__` and `choose_database`.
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

    if not TYPE_CHECKING:  # a type checker takes the fields for the arguments, as in every class of settings

        def __init__(self, /, **values: object) -> None:
            """
            Make the settings from the arguments and the other sources.

            An argument wins over the environment for each field. Arguments that name the database by its parts have to
            win over a URI from there too, which is another field, and once the sources are merged nobody knows any more
            what was an argument. So the empty URI, which asks for the built one, goes along with them here.
            """
            cls = type(self)
            # As pydantic-settings reads them, which knows the aliases, and names in lower case where a class allows it.
            arguments = InitSettingsSource(cls, values).init_kwargs
            if _find_input(cls, _DATABASE_URI, arguments) is PydanticUndefined and _has_database_part(cls, arguments):
                values = _with_empty_uri(cls, values)
            super().__init__(**values)

    def __repr_args__(self) -> Iterator[tuple[str | None, object]]:
        """
        Give ``repr()`` and ``str()`` the values that `redacted_settings_dump` gives the log.

        They come from the dump, where a model inside is a dictionary, whose keys tell which of its values are secret.
        What a field leaves out of the dump is not shown.
        """
        shown = redacted_settings_dump(self)
        for name, value in super().__repr_args__():
            yield name, value if name is None else shown.get(name, REDACTED)

    @field_validator(
        "BACKEND_CORS_ORIGINS",
        "BACKEND_CORS_ALLOW_METHODS",
        "BACKEND_CORS_ALLOW_HEADERS",
        "BACKEND_CORS_EXPOSE_HEADERS",
        mode="before",
    )
    @classmethod
    def assemble_cors_origins(cls, v: str | list[str]) -> list[str] | str:
        """Parse a CORS setting from a JSON list or a comma-separated string, or return a list as-is."""
        if isinstance(v, str):
            if v.strip().startswith("["):
                return json.loads(v)
            return [i.strip() for i in v.split(",") if i.strip()]
        if isinstance(v, list):
            return v
        raise ValueError(v)

    @field_validator(
        "REQUEST_ID_HEADER", "REQUEST_MAX_BYTES", "API_CACHE_CONTROL", "EVENT_LOOP_STALL_SECONDS", mode="before"
    )
    @classmethod
    def switch_off(cls, v: object) -> object:
        """Take `off` and an empty text for None. An empty variable is the default, which may be on in a class."""
        return None if isinstance(v, str) and v.lower() in {"", "off"} else v

    @field_validator("REQUEST_ID_HEADER")
    @classmethod
    def check_request_id_header(cls, v: str | None) -> str | None:
        """Refuse what is no name of a header."""
        if v is not None and _HEADER_NAME.fullmatch(v) is None:
            msg = "the name of a header has letters, digits and hyphens"
            raise ValueError(msg)
        return v

    @field_validator("API_CACHE_CONTROL")
    @classmethod
    def check_api_cache_control(cls, v: str | None) -> str | None:
        """Refuse what no header can have."""
        if v is not None and _HEADER_VALUE.fullmatch(v) is None:
            msg = "the value of this header is printable ASCII"
            raise ValueError(msg)
        return v

    @field_validator("REFRESH_TOKEN_COOKIE")
    @classmethod
    def check_refresh_token_cookie(cls, v: str | None) -> str | None:
        """Refuse a name that makes no cookie, and take an empty one for none."""
        if not v:
            return None
        if v.lower().startswith("__host-"):
            msg = "a browser takes a cookie with __Host- only for the path /, and this one has the path of the login"
            raise ValueError(msg)
        _check_cookie_name(v)
        return v

    @field_validator("BACKEND_CORS_ALLOW_METHODS")
    @classmethod
    def write_methods_in_capitals(cls, v: list[str]) -> list[str]:
        """Take the methods in lower case too, as a browser never sends them."""
        return [method.upper() for method in v]

    @model_validator(mode="before")
    @classmethod
    def choose_database(cls, data: object) -> object:
        """
        Decide between the URI and the POSTGRES_* fields that name the database.

        A URI that is given wins, then such a field that is given, then a URI that is the default of the class, then the
        defaults of the fields. So the environment always wins over a class. An empty URI asks for the built one;
        `__init__` has put one here if one of the fields is an argument and the URI is not.
        """
        if not isinstance(data, dict):
            return data
        given = _find_input(cls, _DATABASE_URI, data)
        if given is not PydanticUndefined and given:
            return data
        field = cls.model_fields[_DATABASE_URI]
        has_default = not field.is_required() and (field.default_factory is not None or bool(field.default))
        if has_default and not _has_database_part(cls, data):
            return data
        # Asked for in the input, since a class can leave its defaults without validation.
        return _with_empty_uri(cls, data)

    @field_validator("SQLALCHEMY_DATABASE_URI", mode="before")
    @classmethod
    def build_database_uri(cls, v: object, info: ValidationInfo) -> object:
        """Build the URI from the POSTGRES_* fields, whatever gave them their values, where it is empty."""
        # A class may declare a part as a `ClassVar`, which is no field.
        parts = {part: getattr(cls, part) for part in _DATABASE_PARTS if part not in cls.model_fields} | info.data
        if v or not parts.keys() >= set(_DATABASE_PARTS):
            # A part is missing when its own validation has failed, which is reported then.
            return v
        user, password, server, port, database = (_plain(parts[part]) for part in _DATABASE_PARTS)
        credentials = f"{_uri_part(user, ':/')}:{_uri_part(password, '@')}"
        address = f"{server}:{port}" if port else server
        # The database stays as it is: what follows a `?` in it are options of the connection, which have no field.
        return f"postgresql+psycopg://{credentials}@{address}/{database}"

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
    def check_secret_key(self) -> Self:
        """
        Require a configured SECRET_KEY of sufficient length in production.

        Development only warns about a short key, and may run on the generated one, with a warning when there are
        several workers.
        """
        key = str(_plain(self.SECRET_KEY))
        key_bytes = len(key.encode("utf-8"))
        if self.APP_ENV == "production":
            if key == _GENERATED_SECRET_KEY:
                msg = "SECRET_KEY must be set in production (KWIK_SECRET_KEY)"
                raise ValueError(msg)
            if key_bytes < SECRET_KEY_MIN_BYTES:
                msg = f"SECRET_KEY must be at least {SECRET_KEY_MIN_BYTES} bytes in production (got {key_bytes})"
                raise ValueError(msg)
        elif key_bytes < SECRET_KEY_MIN_BYTES:
            logger.warning(
                f"SECRET_KEY is {key_bytes} bytes; production requires at least {SECRET_KEY_MIN_BYTES}",
            )
        elif key == _GENERATED_SECRET_KEY and self.BACKEND_WORKERS > 1:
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
# The same in the URI of a PostgreSQL database whose user has a character in the name that ends it in other URLs.
_DATABASE_CREDENTIALS = re.compile(r"(postgres\w*(?:\+\w+)?://)([^:/]*[@?#][^:/]*:).+@")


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
    redacted = text
    for credentials in (_DATABASE_CREDENTIALS, _URL_CREDENTIALS):
        redacted = credentials.sub(rf"\g<1>\g<2>{REDACTED}@", redacted)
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


class _SettingsSource:
    """
    A class or a function of an application that makes its settings. It is called at the first read, and once.

    It is a `kwik._state.Running`, for the runs of an `AsyncRunner` with a factory.
    """

    def __init__(self, make: Callable[[], object], check: Callable[[object], None] | None = None) -> None:
        """Keep what makes the settings, and `check`, which raises for a result that is none."""
        self._make = make
        self._check = check
        self._made: BaseKwikSettings | None = None
        self._is_making = False
        # Whether the function has returned the object of `use_settings`, behind which a test may put other settings.
        self._is_of_process = False
        # Not a plain lock: a function that reads these settings itself then gets an error, and does not wait.
        self._lock = RLock()

    def made(self) -> BaseKwikSettings | None:
        """Return the settings, or None when nobody has read them."""
        return _part.made_of_process() if self._is_of_process else self._made

    def kind(self) -> type | None:
        """Return the class of the settings, or None for a function that was not called yet."""
        made = self.made()
        if made is not None:
            return type(made)
        return self._make if isinstance(self._make, type) else None

    def get(self) -> BaseKwikSettings:
        """Return the settings. An error of what makes them is raised as it is, and the next read tries again."""
        if self._made is None and not self._is_of_process:
            with self._lock:
                if self._made is None and not self._is_of_process:
                    self._call()
        return _part.of_process() if self._is_of_process else cast("BaseKwikSettings", self._made)

    def _call(self) -> None:
        """
        Make the settings, and keep them.

        Raises:
            RuntimeError: If the function has called for these settings itself

        """
        if self._is_making:
            msg = (
                f"{describe_callable(self._make)} reads the settings that it is to make, through what use_settings has "
                "returned: let it read the environment, or settings of its own"
            )
            raise RuntimeError(msg)
        self._is_making = True
        try:
            # Whoever reads first may serve a request, whose settings are not for a function of the process.
            with running(None):
                made = self._make()
        finally:
            self._is_making = False
        if self._check is not None:
            self._check(made)
        if _is_what_use_settings_returns(made):
            self._is_of_process = True
        else:
            self._made = cast("BaseKwikSettings", made)


def _describe_wrong(given: object) -> str:
    """Return what was given in the place of settings. Not the `repr` of an object, which may show what it holds."""
    if _is_what_use_settings_returns(given):
        return "what use_settings has returned"
    # `crud_users` and the like have a class of their own, which says less than the one in use.
    return repr(given) if isinstance(given, type) else f"an instance of {describe_callable(given.__class__)}"


class _SettingsPart(Part[BaseKwikSettings]):
    """
    The settings, as a part of kwik: they are given as what makes them, and a test replaces them with an instance.

    What runs now has its own settings, and these count before those of the process.
    """

    def __init__(self) -> None:
        """Begin without settings: kwik has none of its own to use in their place."""
        super().__init__("settings", kind=BaseKwikSettings, make=self._refuse_to_make)
        self._source: _SettingsSource | None = None

    def take_from(self, make: Callable[[], BaseKwikSettings]) -> None:
        """
        Take the class or the function of the application, once. It is not called here.

        Raises:
            TypeError: If it is an instance, or nothing that makes settings
            RuntimeError: If something was given already, or if a function for files has read the environment

        """
        is_class = isinstance(make, type) and issubclass(make, BaseKwikSettings)
        is_function = callable(make) and not isinstance(make, (type, BaseKwikSettings))
        if not is_class and not is_function:
            msg = (
                "use_settings takes a class derived from BaseKwikSettings or a function that returns an instance of "
                f"one, as {self.line_to_use(self.example)}, and got {_describe_wrong(make)}"
            )
            raise TypeError(msg)
        name = describe_callable(make)

        def check(made: object) -> None:
            if _is_what_use_settings_returns(made) or not isinstance(made, BaseKwikSettings):
                msg = (
                    f"{name}, given to use_settings, has to return an instance of a class derived from "
                    f"BaseKwikSettings, and returned {_describe_wrong(made)}"
                )
                raise TypeError(msg)

        with self._lock:
            self._refuse_a_second_or_late_call()
            self._source, self._given = _SettingsSource(make, check), name

    @property
    def example(self) -> str:
        """The name of a class of an application, for the line that an error shows."""
        return "Settings"

    @property
    def _used_without(self) -> str:
        """What kwik has done without the settings, for an error."""
        return "read the environment for a stored file"

    def line_to_use(self, name: str) -> str:
        """Return the line with which an application gives the class of this name, for an error."""
        return f"use_settings({name})"

    @property
    def is_given(self) -> bool:
        """Whether an application has given settings, or a test has for now."""
        return self._replacement() is not None or self._source is not None

    def _innermost(self) -> Running | None:
        """
        Return what runs now and has settings of its own, else what makes those of the process.

        An application on whose state somebody has put the object that reads these settings has none of its own.
        """
        now = running_now()
        return self._source if now is None or _is_what_use_settings_returns(now.made()) else now

    def in_use(self) -> BaseKwikSettings | None:
        """Return the settings in use, or None when they are not made yet."""
        replacement, innermost = self._replacement(), self._innermost()
        return innermost.made() if replacement is None and innermost is not None else replacement

    def current(self) -> BaseKwikSettings:
        """Return what a test has given last, else the settings of what runs now, else those of the process."""
        return self._read(self._innermost())

    def of_process(self) -> BaseKwikSettings:
        """Return what a test has given last, else the settings of the process, whatever runs now."""
        return self._read(self._source)

    def made_of_process(self) -> BaseKwikSettings | None:
        """Return what `of_process` does, or None when they are not made yet."""
        replacement = self._replacement()
        return self._source.made() if replacement is None and self._source is not None else replacement

    def _read(self, source: Running | None) -> BaseKwikSettings:
        """Return what a test has given last, else the settings of `source`."""
        replacement = self._replacement()
        if replacement is not None:
            return replacement
        return self._refuse_to_make() if source is None else source.get()

    def known_kind(self) -> type | None:
        """Return the class of the settings in use, or None when only making them would tell."""
        replacement, innermost = self._replacement(), self._innermost()
        if replacement is not None:
            return type(replacement)
        return None if innermost is None else innermost.kind()

    def kind_in_use(self) -> type:
        """Return the class of what `current` returns as far as it is known, and make nothing for it."""
        return self.known_kind() or self.kind

    def for_files(self) -> UploadSettings:
        """
        Return the settings in use, or those of the environment when nobody has given any.

        The second is a use of the part: what a file was stored with would not hold for the next one.
        """
        if not self.is_given:
            with self._lock:
                if not self.is_given:
                    # Only these: the whole `BaseKwikSettings` would need the secret key in production.
                    settings = UploadSettings()
                    self._first_use = self._first_use or _caller()
                    return settings
        return self.current()

    def require(self, who: str, line: str) -> None:
        """Raise a `TypeError` that names both ways to give `who` its settings, if an application has given none."""
        if not self.is_given:
            msg = (
                f"{who} has no settings: write `settings = {self.line_to_use(self.example)}` beside your models, in a "
                f"module that is imported before this line runs, or give them here, as {line}"
            )
            raise TypeError(msg)

    def _refuse_to_make(self) -> BaseKwikSettings:
        """Raise the error for a read where there are no settings."""
        msg = f"there are no settings: write `settings = {self.line_to_use(self.example)}` beside your models"
        raise TypeError(msg)


# What makes the comparison of pydantic read the values of the settings, and not only their class.
_READ_BY_COMPARISON: Final = frozenset(
    {"__pydantic_extra__", "__pydantic_fields_set__", "__pydantic_generic_metadata__", "__pydantic_private__"}
)


class _HandsOnSettings(_HandsOn):
    """What `use_settings` returns: it also hands on what Python and pydantic do with settings besides their fields."""

    __slots__ = ()
    _kwik_part: ClassVar[_SettingsPart]

    def __getattr__(self, name: str) -> Any:  # noqa: ANN401 - whatever the settings have
        """
        Read an attribute of the settings in use.

        Some versions of pydantic ask for a name of their own in `isinstance`. The class has it, so that makes nothing.
        """
        if name in _READ_BY_COMPARISON:
            return getattr(self._kwik_part.current(), name)
        if name.startswith("__pydantic_"):
            return getattr(self._kwik_part.kind_in_use(), name)
        return super().__getattr__(name)

    def __copy__(self) -> BaseKwikSettings:
        """Return a copy of the settings, which changes nothing else when it is changed."""
        return copy.copy(self._kwik_part.current())

    def __deepcopy__(self, memo: dict[int, Any]) -> BaseKwikSettings:
        """Return a copy of the settings and of what they hold."""
        return copy.deepcopy(self._kwik_part.current(), memo)

    def __reduce_ex__(self, protocol: SupportsIndex, /) -> str | tuple[Any, ...]:
        """Let `pickle` take the settings: where that is read, as in another process, an instance of them comes out."""
        return self._kwik_part.current().__reduce_ex__(protocol)

    def __repr__(self) -> str:
        """Return the `repr` of the settings, which hides the secrets."""
        return repr(self._kwik_part.current())

    def __str__(self) -> str:
        """Return the settings as a text, which hides the secrets."""
        return str(self._kwik_part.current())

    def __format__(self, spec: str) -> str:
        """Return the settings as they are in an f-string."""
        return format(self._kwik_part.current(), spec)

    def __eq__(self, other: object) -> bool:
        """Compare the settings."""
        return self is other or self._kwik_part.current() == other

    def __hash__(self) -> int:
        """Return the hash of the settings. Most have none, which is an error."""
        return hash(self._kwik_part.current())

    def __iter__(self) -> Iterator[tuple[str, Any]]:
        """Return the names and the values, as `dict` asks for them."""
        return iter(self._kwik_part.current())


def _is_what_use_settings_returns(given: object) -> bool:
    """Return whether this is the object that hands on to the settings in use, and no settings or other part itself."""
    return issubclass(type(given), _HandsOnSettings)


_part = _SettingsPart()
PARTS[_part.name] = _part


def use_settings[S: BaseKwikSettings](make: type[S] | Callable[[], S]) -> S:
    """
    Give kwik the settings of the application, and return an object that reads as they do.

    An application calls it once, in a module that the others import: ``settings = use_settings(Settings)``. It takes
    the class, or a function that returns the settings, which is called at the first read. `Kwik`, `AsyncRunner`,
    `SmtpSender` and the functions for files then need no settings of their own.

    The object has the settings of the application that serves the request, or of the run of an `AsyncRunner` with a
    factory of its own, and else those of the process. In a test, `kwik.testing.using` comes before all of them. So read
    a field where you need it: a value that a module keeps is that of the process.

    Raises:
        TypeError: If `make` is an instance, or nothing that makes settings. A function that returns something else
            raises it at the first read.
        RuntimeError: If it was called already, or if a function for files has read the environment

    """
    _part.take_from(make)
    return cast("S", handle_of(_part, base=_HandsOnSettings))


def _current_settings() -> BaseKwikSettings | None:
    """Return the settings that the object of `use_settings` reads, or None where there are none at all."""
    return _part.current() if _part.is_given or running_now() is not None else None


def _known_kind_of_settings() -> type | None:
    """Return the class of the settings in use, or None when only making them would tell."""
    return _part.known_kind()


def _require_settings(who: str, line: str) -> None:
    """
    Look whether an application, or a test for now, has given settings, and make none.

    Raises:
        TypeError: If not. The error names `who` needs them and both ways to give them, of which `line` is the second.

    """
    _part.require(who, line)


def _upload_settings(given: UploadSettings | None) -> UploadSettings:
    """Return the settings for one call of a function for files: `given`, else those in use, else the environment."""
    return _part.for_files() if given is None or _is_what_use_settings_returns(given) else given


def _settings_to_keep(given: BaseKwikSettings | None, who: str, line: str) -> BaseKwikSettings:
    """
    Return the settings for something that keeps them for its life: `given`, else those of the process.

    The object of `use_settings` counts as none: what it reads may change, and be that of another application.

    Raises:
        TypeError: As `_require_settings`

    """
    if given is not None and not _is_what_use_settings_returns(given):
        return given
    _require_settings(who, line)
    return _part.of_process()
