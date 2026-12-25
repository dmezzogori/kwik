"""Unit tests for the hardening that followed the December 2026 security audit."""

from __future__ import annotations

import json
import pickle
from datetime import UTC, datetime
from http import HTTPStatus
from typing import TYPE_CHECKING
from unittest.mock import MagicMock

import pytest
from fastapi import FastAPI
from fastapi.testclient import TestClient
from pydantic import BaseModel, Field, SecretStr, TypeAdapter, ValidationError
from sqlalchemy import select
from starlette.testclient import WebSocketDenialResponse

from kwik.auth import AuthSession, InMemoryAuthSessionStore, revoke_user_sessions
from kwik.crud.autocrud import _is_sensitive_column, sort_query
from kwik.database import create_async_engine, create_engine
from kwik.exceptions import BadRequestError, KwikError, kwik_exception_handler, value_error_handler
from kwik.models import User
from kwik.security import (
    create_refresh_token,
    create_token,
    decode_token,
    generate_password_reset_token,
    verify_password_reset_token,
)
from kwik.settings import REDACTED, SECRET_KEY_MIN_BYTES, BaseKwikSettings, redacted_settings_dump

if TYPE_CHECKING:
    from kwik.crud import NoUserCtx

NOW = datetime(2026, 1, 1, tzinfo=UTC)
FAR_AWAY = datetime(2100, 1, 1, tzinfo=UTC)
USER_ID = 7
STRONG_KEY = "k" * SECRET_KEY_MIN_BYTES
SHORT_KEY = "k" * (SECRET_KEY_MIN_BYTES - 1)
SECRET_INPUT = "the-secret-input-value"
DATABASE_PASSWORD = "the-password-of-the-database"
BAD_REQUEST = "Name a year after 1900"


class TestSettingsDefaults:
    """Settings are safe unless configured otherwise."""

    def test_debug_is_off_unless_set(self) -> None:
        """Development no longer switches DEBUG on by itself, and production never has it."""
        assert BaseKwikSettings().DEBUG is False
        assert BaseKwikSettings(DEBUG=True).DEBUG is True
        assert BaseKwikSettings(APP_ENV="production", SECRET_KEY=STRONG_KEY, DEBUG=True).DEBUG is False

    def test_docs_default_follows_the_environment(self) -> None:
        """Development serves the API documentation, production does not unless asked."""
        assert BaseKwikSettings().EXPOSE_DOCS is True
        assert BaseKwikSettings(APP_ENV="production", SECRET_KEY=STRONG_KEY).EXPOSE_DOCS is False
        assert BaseKwikSettings(APP_ENV="production", SECRET_KEY=STRONG_KEY, EXPOSE_DOCS=True).EXPOSE_DOCS is True

    def test_subclass_default_for_docs_is_respected(self) -> None:
        """An application that sets EXPOSE_DOCS in its settings class keeps that value in production."""

        class AppSettings(BaseKwikSettings):
            EXPOSE_DOCS: bool | None = True

        assert AppSettings(APP_ENV="production", SECRET_KEY=STRONG_KEY).EXPOSE_DOCS is True

    def test_production_requires_a_configured_secret_key(self) -> None:
        """Production refuses the generated key and a key shorter than 32 bytes."""
        with pytest.raises(ValidationError, match="SECRET_KEY must be set"):
            BaseKwikSettings(APP_ENV="production")
        with pytest.raises(ValidationError, match="at least"):
            BaseKwikSettings(APP_ENV="production", SECRET_KEY=SHORT_KEY)
        assert BaseKwikSettings(APP_ENV="production", SECRET_KEY=STRONG_KEY).SECRET_KEY == STRONG_KEY

    def test_development_accepts_a_short_secret_key(self) -> None:
        """Development only warns about a short key."""
        assert BaseKwikSettings(SECRET_KEY=SHORT_KEY).SECRET_KEY == SHORT_KEY


class TestSecretsStayOutOfTexts:
    """What a class of settings prints of itself holds no secret."""

    @pytest.fixture
    def settings(self) -> BaseKwikSettings:
        """Return settings whose secrets are known."""
        return BaseKwikSettings(
            SECRET_KEY=STRONG_KEY, POSTGRES_PASSWORD=DATABASE_PASSWORD, FIRST_SUPERUSER_PASSWORD=SECRET_INPUT
        )

    def test_settings_do_not_print_them(self, settings: BaseKwikSettings) -> None:
        """Neither ``repr()`` nor ``str()`` has them, also not as a part of the URI; a dump keeps them."""
        for text in (repr(settings), str(settings)):
            assert [secret for secret in (STRONG_KEY, DATABASE_PASSWORD, SECRET_INPUT) if secret in text] == []

        copy = BaseKwikSettings(**settings.model_dump())
        assert copy.SECRET_KEY == STRONG_KEY
        assert copy.SQLALCHEMY_DATABASE_URI == settings.SQLALCHEMY_DATABASE_URI

    def test_the_secrets_of_a_subclass_neither(self) -> None:
        """Whatever it declares anew or adds, by the names that count in the dump for the log."""

        class Account(BaseModel):
            number: str = "account-7"
            password: str = SECRET_INPUT

        class AppSettings(BaseKwikSettings):
            SECRET_KEY: str = STRONG_KEY
            PAYMENT_API_KEY: str = SECRET_INPUT
            PAYMENT_URL: str = "https://pay.example.com"
            PAYMENT_ACCOUNT: Account = Account()
            LEFT_OUT: Account = Field(default=Account(), exclude=True)

        printed = repr(AppSettings())

        assert STRONG_KEY not in printed
        assert SECRET_INPUT not in printed
        assert "PAYMENT_URL='https://pay.example.com'" in printed
        assert "account-7" in printed

    @pytest.mark.parametrize(
        "wrong", [{"SECRET_KEY": SHORT_KEY}, {"SECRET_KEY": STRONG_KEY, "POSTGRES_PASSWORD": [DATABASE_PASSWORD]}]
    )
    def test_a_refused_configuration_does_not_print_them(self, wrong: dict[str, object]) -> None:
        """The error that stops the start names the field, and quotes nothing of what was given."""
        with pytest.raises(ValidationError) as refused:
            BaseKwikSettings(APP_ENV="production", FIRST_SUPERUSER_PASSWORD=SECRET_INPUT, **wrong)

        text = str(refused.value)
        assert [secret for secret in (SECRET_INPUT, DATABASE_PASSWORD, wrong["SECRET_KEY"]) if secret in text] == []


class SecretSettings(BaseKwikSettings):
    """Settings that declare each secret as one."""

    SECRET_KEY: SecretStr
    POSTGRES_PASSWORD: SecretStr
    FIRST_SUPERUSER_PASSWORD: SecretStr
    SQLALCHEMY_DATABASE_URI: SecretStr = SecretStr("")


class TestSecretsAsSecretStr:
    """A subclass may declare the secrets of kwik as `SecretStr`."""

    @pytest.fixture
    def secret_settings(self) -> SecretSettings:
        """Return settings of such a class."""
        return SecretSettings(
            SECRET_KEY=SecretStr(STRONG_KEY),
            POSTGRES_PASSWORD=SecretStr(DATABASE_PASSWORD),
            FIRST_SUPERUSER_PASSWORD=SecretStr(SECRET_INPUT),
        )

    def test_tokens_are_signed_with_the_key(self, secret_settings: SecretSettings) -> None:
        """As with the same key in a class that has it as a string."""
        plain = BaseKwikSettings(SECRET_KEY=STRONG_KEY)

        token = create_token(user_id=USER_ID, settings=secret_settings).access_token

        assert decode_token(token=token, settings=plain).sub == USER_ID
        assert decode_token(token=token, settings=secret_settings).sub == USER_ID

    async def test_reset_and_refresh_tokens_too(
        self, secret_settings: SecretSettings, no_user_context: NoUserCtx
    ) -> None:
        """Each function that signs or checks a token reads the key."""
        refresh = create_refresh_token(
            user_id=USER_ID, session_id="session", token_id="token", expires_at=FAR_AWAY, settings=secret_settings
        )
        reset = generate_password_reset_token(
            email="nobody@example.com", settings=secret_settings, password_hash="hash"
        )

        assert decode_token(token=refresh, settings=secret_settings, token_type="refresh").sid == "session"
        assert await verify_password_reset_token(token=reset, settings=secret_settings, context=no_user_context) is None

    def test_the_engines_connect_with_the_password(self, secret_settings: SecretSettings) -> None:
        """The URI is built from the parts, and both engines read it."""
        assert create_engine(secret_settings).url.password == DATABASE_PASSWORD
        assert create_async_engine(secret_settings).url.password == DATABASE_PASSWORD

    def test_a_short_key_is_refused_in_production(self) -> None:
        """The length of the key counts, and that of what stands for it in a text does not."""
        given = {"POSTGRES_PASSWORD": DATABASE_PASSWORD, "FIRST_SUPERUSER_PASSWORD": SECRET_INPUT}

        with pytest.raises(ValidationError, match="at least"):
            SecretSettings(APP_ENV="production", SECRET_KEY=SHORT_KEY, **given)
        assert SecretSettings(APP_ENV="production", SECRET_KEY=STRONG_KEY, **given).APP_ENV == "production"


class TestRedaction:
    """The settings dump hides more secret-looking names, and looks inside containers."""

    def test_more_secret_names_and_nested_values_are_redacted(self) -> None:
        """Key, credential and private-key fields are hidden, also inside dictionaries and lists."""

        class AppSettings(BaseKwikSettings):
            STRIPE_API_KEY: str = "sk-value"
            SMTP_PASS: str = "smtp-value"
            SIGNING_PRIVATE_PEM: str = "pem-value"
            STORAGE: dict[str, str]
            REPLICAS: list[str]

        dump = redacted_settings_dump(
            AppSettings(
                STORAGE={"bucket": "public-bucket", "secret_access_key": "nested-value"},
                REPLICAS=["postgresql://user:replica-password@replica/db"],
            ),
        )

        assert dump["STRIPE_API_KEY"] == REDACTED
        assert dump["SMTP_PASS"] == REDACTED
        assert dump["SIGNING_PRIVATE_PEM"] == REDACTED
        assert dump["STORAGE"] == {"bucket": "public-bucket", "secret_access_key": REDACTED}
        assert "replica-password" not in json.dumps(dump["REPLICAS"])


class TestValueErrorHandler:
    """Only the message of a plain ValueError reaches the client, and each error is logged without it."""

    @pytest.mark.asyncio
    async def test_plain_value_error_message_is_returned(self) -> None:
        """A ValueError raised for the client keeps its message."""
        response = await value_error_handler(MagicMock(), ValueError("Invalid filter field 'x'"))

        assert json.loads(response.body) == {"detail": "Invalid filter field 'x'"}

    @pytest.mark.asyncio
    async def test_validation_error_is_not_echoed(self) -> None:
        """A pydantic ValidationError, which quotes its input, gets a generic message."""

        class Model(BaseModel):
            number: int

        with pytest.raises(ValidationError) as caught:
            Model(number=SECRET_INPUT)

        response = await value_error_handler(MagicMock(), caught.value)

        assert SECRET_INPUT in str(caught.value)
        assert json.loads(response.body) == {"detail": "Invalid request"}

    def test_a_subclass_is_logged_without_its_message(self, loguru_messages: list[str]) -> None:
        """The log names the error and the request, also of a WebSocket, and nothing of the data."""
        app = FastAPI(exception_handlers={ValueError: value_error_handler})

        @app.get("/number")
        @app.websocket("/socket")
        async def read_number() -> None:
            TypeAdapter(int).validate_python(SECRET_INPUT)

        with TestClient(app) as client:
            assert client.get("/number").status_code == HTTPStatus.BAD_REQUEST
            with pytest.raises(WebSocketDenialResponse), client.websocket_connect("/socket"):
                pass

        logged = "".join(loguru_messages)
        assert "ValidationError in GET /number: " in logged
        assert "ValidationError in WebSocket /socket: " in logged
        assert SECRET_INPUT not in logged

    def test_a_plain_error_is_logged_too(self, loguru_messages: list[str]) -> None:
        """The line says what a later kwik answers, and nothing of the data."""
        app = FastAPI(exception_handlers={ValueError: value_error_handler})

        @app.get("/number")
        async def read_number() -> None:
            int(SECRET_INPUT)

        with TestClient(app) as client:
            response = client.get("/number")

        assert response.status_code == HTTPStatus.BAD_REQUEST
        assert SECRET_INPUT in response.json()["detail"]
        assert len(loguru_messages) == 1
        assert "ValueError in GET /number: " in loguru_messages[0]
        assert "kwik 3 will answer with 500" in loguru_messages[0]
        assert "BadRequestError" in loguru_messages[0]
        assert SECRET_INPUT not in loguru_messages[0]


class TestBadRequestError:
    """The error for a request that cannot be answered, with a text for the client."""

    def test_it_is_an_error_of_kwik_and_a_value_error(self) -> None:
        """Code that catches a ValueError of kwik still does, and reads the same text."""
        with pytest.raises(ValueError, match=f"^{BAD_REQUEST}$") as caught:
            raise BadRequestError(BAD_REQUEST)

        assert isinstance(caught.value, KwikError)
        assert caught.value.status_code == HTTPStatus.BAD_REQUEST
        assert caught.value.detail == BAD_REQUEST
        assert pickle.loads(pickle.dumps(caught.value)).detail == BAD_REQUEST  # noqa: S301 - made here

    @pytest.mark.parametrize(
        "handlers",
        [
            {ValueError: value_error_handler},
            {ValueError: value_error_handler, KwikError: kwik_exception_handler},
        ],
    )
    def test_the_client_gets_its_text(self, loguru_messages: list[str], handlers: dict[type, object]) -> None:
        """With a 400 and nothing in the log, whichever handlers of kwik an application has."""
        app = FastAPI(exception_handlers=handlers)

        @app.get("/number")
        async def read_number() -> None:
            raise BadRequestError(BAD_REQUEST)

        with TestClient(app) as client:
            response = client.get("/number")

        assert (response.status_code, response.json()) == (HTTPStatus.BAD_REQUEST, {"detail": BAD_REQUEST})
        assert loguru_messages == []

    def test_sorting_by_what_is_no_column(self) -> None:
        """`sort_query`, which an application calls with the fields of the client, raises it too."""
        with pytest.raises(BadRequestError, match=r"^Invalid sort field 'shoe_size'$"):
            sort_query(model=User, stmt=select(User), sort=[("shoe_size", "asc")])


class TestListFieldDefaults:
    """Without an allowlist, secret-looking columns are not filterable or sortable."""

    @pytest.mark.parametrize("name", ["hashed_password", "key_hash", "api_token", "client_secret", "PasswordSalt"])
    def test_secret_looking_columns_are_excluded(self, name: str) -> None:
        """Names that suggest a secret are left out of the default list fields."""
        assert _is_sensitive_column(name)

    @pytest.mark.parametrize("name", ["id", "name", "email", "is_active", "created_at"])
    def test_ordinary_columns_are_kept(self, name: str) -> None:
        """Ordinary names stay available."""
        assert not _is_sensitive_column(name)


class TestRevokeUserSessions:
    """``revoke_user_sessions`` revokes through the store."""

    async def test_revokes_through_the_store(self) -> None:
        """The store revokes and the call reports it."""
        store = InMemoryAuthSessionStore()
        await store.create(
            AuthSession(id="s-1", user_id=USER_ID, created_at=NOW, expires_at=NOW, refresh_token_id="jti")
        )

        assert await revoke_user_sessions(user_id=USER_ID, store=store, now=NOW) is True
        record = await store.get("s-1")
        assert record is not None
        assert record.revoked_at == NOW

    async def test_reports_when_nothing_was_revoked(self) -> None:
        """Without a store there is nothing to revoke, and the call says so."""
        assert await revoke_user_sessions(user_id=USER_ID, store=None) is False
