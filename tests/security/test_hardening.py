"""Unit tests for the hardening that followed the December 2026 security audit."""

from __future__ import annotations

import json
import pickle
from datetime import UTC, datetime
from http import HTTPStatus
from unittest.mock import MagicMock

import pytest
from fastapi import FastAPI
from fastapi.testclient import TestClient
from pydantic import BaseModel, TypeAdapter, ValidationError
from sqlalchemy import select
from starlette.testclient import WebSocketDenialResponse

from kwik.auth import AuthSession, InMemoryAuthSessionStore, revoke_user_sessions
from kwik.crud.autocrud import _is_sensitive_column, sort_query
from kwik.exceptions import BadRequestError, KwikError, kwik_exception_handler, value_error_handler
from kwik.models import User
from kwik.settings import REDACTED, SECRET_KEY_MIN_BYTES, BaseKwikSettings, redacted_settings_dump

NOW = datetime(2026, 1, 1, tzinfo=UTC)
USER_ID = 7
STRONG_KEY = "k" * SECRET_KEY_MIN_BYTES
SHORT_KEY = "k" * (SECRET_KEY_MIN_BYTES - 1)
SECRET_INPUT = "the-secret-input-value"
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
        with pytest.raises(BadRequestError, match=r"^Invalid sort field 'shoe_size' for model User$"):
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
