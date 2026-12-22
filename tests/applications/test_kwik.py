"""Tests for Kwik application class and seeding functionality."""

from __future__ import annotations

import threading
import time
from typing import TYPE_CHECKING
from unittest.mock import MagicMock

import pytest
from fastapi.testclient import TestClient
from pydantic import SecretStr
from sqlalchemy import create_engine as sqlalchemy_create_engine
from sqlalchemy.exc import OperationalError
from sqlalchemy.orm import Session

from kwik.api.api import api_router
from kwik.applications import Kwik
from kwik.applications.kwik import TIME_ZONE_CHECK_CONNECT_TIMEOUT_SECONDS
from kwik.auth import InMemoryAuthSessionStore
from kwik.crud import Context, crud_users
from kwik.database import create_engine, create_session, session_scope
from kwik.logging import logger
from kwik.schemas import UserRegistration
from kwik.settings import BaseKwikSettings, redacted_settings_dump

if TYPE_CHECKING:
    from pathlib import Path

    from sqlalchemy.engine import Engine


class TestKwikApplicationCreation:
    """Test basic Kwik application creation with and without seeding."""

    def test_kwik_creation_without_seed_db(self, settings: BaseKwikSettings) -> None:
        """Test that Kwik can be created without seed_db parameter (default None)."""
        kwik_app = Kwik(settings=settings, api_router=api_router)

        assert kwik_app is not None
        assert kwik_app.settings == settings
        assert kwik_app.app is not None
        assert kwik_app.app.title == settings.PROJECT_NAME

    def test_kwik_creation_with_seed_db(self, settings: BaseKwikSettings) -> None:
        """Test that Kwik can be created with a seed_db callable."""
        mock_seed_db = MagicMock()

        kwik_app = Kwik(settings=settings, api_router=api_router, seed_db=mock_seed_db)

        assert kwik_app is not None
        assert kwik_app.settings == settings
        assert kwik_app.app is not None

    def test_auth_session_store_on_app_state(self, settings: BaseKwikSettings) -> None:
        """The auth session store passed to Kwik is reachable on the app state before startup."""
        store = InMemoryAuthSessionStore()

        kwik_app = Kwik(settings=settings, api_router=api_router, auth_session_store=store)

        assert kwik_app.app.state.auth_session_store is store

    def test_default_has_no_store(self, settings: BaseKwikSettings) -> None:
        """Without a store the app state holds None, so sessions are not checked."""
        kwik_app = Kwik(settings=settings, api_router=api_router)

        assert kwik_app.app.state.auth_session_store is None

    def test_telemetry_config_reaches_fastapi(self, settings: BaseKwikSettings) -> None:
        """The telemetry configuration passed to Kwik is handed to FastAPI; omitted options keep their defaults."""
        kwik_app = Kwik(settings=settings, api_router=api_router, telemetry={"tracing": False})

        assert kwik_app.app._telemetry["tracing"] is False
        assert kwik_app.app._telemetry["metrics"] is True

    def test_default_telemetry_is_fastapi_default(self, settings: BaseKwikSettings) -> None:
        """Without a telemetry configuration FastAPI's defaults apply."""
        kwik_app = Kwik(settings=settings, api_router=api_router)

        assert kwik_app.app._telemetry["tracing"] is True


class TestSeedingFunctionality:
    """Test database seeding functionality during application lifecycle."""

    def test_seed_db_called_during_startup(self, settings: BaseKwikSettings) -> None:
        """Test that seed_db function is called during application startup."""
        mock_seed_db = MagicMock()

        kwik_app = Kwik(settings=settings, api_router=api_router, seed_db=mock_seed_db)

        with TestClient(app=kwik_app.app):
            pass

        mock_seed_db.assert_called_once()

    def test_seed_db_receives_correct_parameters(self, settings: BaseKwikSettings) -> None:
        """Test that seed_db function receives session and settings as parameters."""
        mock_seed_db = MagicMock()

        kwik_app = Kwik(settings=settings, api_router=api_router, seed_db=mock_seed_db)

        with TestClient(app=kwik_app.app):
            pass

        mock_seed_db.assert_called_once()
        call_args = mock_seed_db.call_args

        expected_arg_count = 2
        assert len(call_args[0]) == expected_arg_count
        session, passed_settings = call_args[0]
        assert isinstance(session, Session)
        assert passed_settings == settings

    def test_seed_db_called_once_only(self, settings: BaseKwikSettings) -> None:
        """Test that seed_db is called exactly once during application lifecycle."""
        mock_seed_db = MagicMock()

        kwik_app = Kwik(settings=settings, api_router=api_router, seed_db=mock_seed_db)

        with TestClient(app=kwik_app.app) as client:
            client.get("/api/v1/context/")
            client.get("/api/v1/context/")

        mock_seed_db.assert_called_once()

    def test_no_seeding_when_seed_db_is_none(self, settings: BaseKwikSettings) -> None:
        """Test that no seeding occurs when seed_db is None."""
        kwik_app = Kwik(settings=settings, api_router=api_router, seed_db=None)

        with TestClient(app=kwik_app.app):
            pass

        assert kwik_app._seed_db is None


class TestSeedingBehavior:
    """Test seeding behavior with actual database operations."""

    def test_seed_db_session_functional(self, settings: BaseKwikSettings, engine: Engine) -> None:  # noqa: ARG002
        """Test that the session passed to seed_db can perform database operations; ``engine`` creates the schema."""
        created_user_data = None

        def seed_function(session: Session, _settings: BaseKwikSettings) -> None:
            nonlocal created_user_data
            context = Context(session=session, user=None)
            user = crud_users.create(
                obj_in=UserRegistration(
                    name="Test",
                    surname="Seed",
                    email="seed@example.com",
                    password="testpassword123",
                ),
                context=context,
            )
            created_user_data = {
                "id": user.id,
                "name": user.name,
                "surname": user.surname,
                "email": user.email,
            }

        kwik_app = Kwik(settings=settings, api_router=api_router, seed_db=seed_function)

        with TestClient(app=kwik_app.app):
            pass

        assert created_user_data is not None
        assert created_user_data["name"] == "Test"
        assert created_user_data["surname"] == "Seed"
        assert created_user_data["email"] == "seed@example.com"

    def test_seeded_data_persists(self, settings: BaseKwikSettings, engine: Engine) -> None:
        """Test that data created by seed function persists after application startup."""
        test_email = "persistent@example.com"

        def seed_function(session: Session, _settings: BaseKwikSettings) -> None:
            context = Context(session=session, user=None)
            crud_users.create(
                obj_in=UserRegistration(
                    name="Persistent",
                    surname="User",
                    email=test_email,
                    password="persistentpassword123",
                ),
                context=context,
            )

        kwik_app = Kwik(settings=settings, api_router=api_router, seed_db=seed_function)

        with TestClient(app=kwik_app.app):
            pass

        _session = create_session(engine=engine)
        with session_scope(session=_session) as scoped_session:
            context = Context(session=scoped_session, user=None)
            user = crud_users.get_by_email(email=test_email, context=context)

            assert user is not None
            assert user.email == test_email
            assert user.name == "Persistent"
            assert user.surname == "User"


class TestSeedingErrorHandling:
    """Test error handling in seeding functionality."""

    def test_seed_db_error_handling(self, settings: BaseKwikSettings) -> None:
        """Test that errors in seed function don't crash the application."""

        def failing_seed_function(_session: Session, _settings: BaseKwikSettings) -> None:
            error_message = "Intentional seeding error"
            raise ValueError(error_message)

        kwik_app = Kwik(settings=settings, api_router=api_router, seed_db=failing_seed_function)

        with (
            pytest.raises(ValueError, match="Intentional seeding error"),
            TestClient(app=kwik_app.app),
        ):
            pass

    def test_seed_db_transaction_rollback(self, settings: BaseKwikSettings, engine: Engine) -> None:
        """Test that database changes are rolled back when seed function fails."""
        test_email = "rollback@example.com"

        def failing_seed_function(session: Session, _settings: BaseKwikSettings) -> None:
            context = Context(session=session, user=None)
            crud_users.create(
                obj_in=UserRegistration(
                    name="Rollback",
                    surname="User",
                    email=test_email,
                    password="rollbackpassword123",
                ),
                context=context,
            )
            error_message = "Intentional failure after user creation"
            raise RuntimeError(error_message)

        kwik_app = Kwik(settings=settings, api_router=api_router, seed_db=failing_seed_function)

        with (
            pytest.raises(RuntimeError, match="Intentional failure after user creation"),
            TestClient(app=kwik_app.app),
        ):
            pass

        _session = create_session(engine=engine)
        with session_scope(session=_session) as scoped_session:
            context = Context(session=scoped_session, user=None)
            user = crud_users.get_by_email(email=test_email, context=context)

            assert user is None


REDACTED = "**********"
KNOWN_SECRET_KEY = "known-secret-key-value"
KNOWN_DB_PASSWORD = "known-db-password-value"
KNOWN_SUPERUSER_PASSWORD = "known-superuser-password-value"


class TestStartupLogRedaction:
    """The startup debug log must never contain secret settings values."""

    def test_startup_log_never_contains_secrets(self, settings: BaseKwikSettings) -> None:
        """No secret appears in the debug log, and the redaction marker does."""
        secret_settings = BaseKwikSettings.model_validate(
            {
                **settings.model_dump(),
                "SQLALCHEMY_DATABASE_URI": "",
                "SECRET_KEY": KNOWN_SECRET_KEY,
                "POSTGRES_PASSWORD": KNOWN_DB_PASSWORD,
                "FIRST_SUPERUSER_PASSWORD": KNOWN_SUPERUSER_PASSWORD,
            },
        )
        assert f":{KNOWN_DB_PASSWORD}@" in secret_settings.SQLALCHEMY_DATABASE_URI
        records: list[str] = []
        sink_id = logger.add(records.append, level="DEBUG", format="{message}")
        try:
            with TestClient(app=Kwik(settings=secret_settings, api_router=api_router).app):
                pass
        finally:
            logger.remove(sink_id)

        log = "\n".join(records)
        assert REDACTED in log
        for secret in (KNOWN_SECRET_KEY, KNOWN_DB_PASSWORD, KNOWN_SUPERUSER_PASSWORD):
            assert secret not in log
        assert f":{KNOWN_DB_PASSWORD}@" not in log

    def test_database_uri_password_is_redacted(self) -> None:
        """A password embedded in a URL is replaced, the rest of the URL stays."""
        uri_settings = BaseKwikSettings(POSTGRES_PASSWORD=KNOWN_DB_PASSWORD, POSTGRES_SERVER="db")
        dump = redacted_settings_dump(uri_settings)

        assert dump["SQLALCHEMY_DATABASE_URI"] == f"postgresql+psycopg://postgres:{REDACTED}@db:5432/db"

    def test_redaction_keeps_non_secret_values(self, settings: BaseKwikSettings) -> None:
        """Numbers, booleans and ordinary strings are left readable."""
        dump = redacted_settings_dump(settings)

        assert dump["ACCESS_TOKEN_EXPIRE_MINUTES"] == settings.ACCESS_TOKEN_EXPIRE_MINUTES
        assert dump["POSTGRES_SERVER"] == settings.POSTGRES_SERVER

    def test_redaction_covers_a_subclass_field(self) -> None:
        """Fields added by an application subclass follow the same name rule."""

        class AppSettings(BaseKwikSettings):
            MY_API_TOKEN: str = "subclass-token-value"
            SENTRY_DSN: str = "https://key@sentry.example/1"
            SAFE_NAME: str = "visible"

        dump = redacted_settings_dump(AppSettings())

        assert dump["MY_API_TOKEN"] == REDACTED
        assert dump["SENTRY_DSN"] == REDACTED
        assert dump["SAFE_NAME"] == "visible"

    def test_redaction_covers_secret_str_values(self) -> None:
        """SecretStr fields are redacted whatever their name."""

        class AppSettings(BaseKwikSettings):
            OPAQUE: SecretStr = SecretStr("hidden-value")

        assert redacted_settings_dump(AppSettings())["OPAQUE"] == REDACTED


class TestLifespanSettingsDump:
    """The startup settings dump is built only when debug logging is enabled."""

    def test_settings_dump_not_built_below_debug(
        self, settings: BaseKwikSettings, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        """With the default INFO handler, the settings dump is never formatted."""
        pformat_mock = MagicMock()
        monkeypatch.setattr("kwik.applications.kwik.pformat", pformat_mock)

        with TestClient(app=Kwik(settings=settings, api_router=api_router).app):
            pass

        pformat_mock.assert_not_called()

    def test_settings_dump_logged_at_debug(self, settings: BaseKwikSettings) -> None:
        """At DEBUG the settings dump is logged once at startup."""
        messages: list[str] = []
        handler_id = logger.add(messages.append, level="DEBUG", format="{message}")
        try:
            with TestClient(app=Kwik(settings=settings, api_router=api_router).app):
                pass
        finally:
            logger.remove(handler_id)

        dumps = [message for message in messages if "Initializing Kwik application with settings" in message]
        assert len(dumps) == 1


TIME_ZONE_WARNING = "Database time zone is"
UNREACHABLE_PORT = "1"
UNKNOWN_OPTION = "unknown_option=1"
SHORT_BOUND_SECONDS = 0.05
SLOW_CHECK_SECONDS = 1.0
NON_UTC_TIME_ZONE = "Europe/Rome"


class TestDatabaseTimeZoneCheck:
    """The lifespan warns when the database time zone is not UTC, and never fails because of the check."""

    def test_lifespan_is_quiet_for_a_utc_database(
        self, settings: BaseKwikSettings, loguru_messages: list[str], monkeypatch: pytest.MonkeyPatch
    ) -> None:
        """A UTC database produces no time zone warning."""
        monkeypatch.setenv("PGTZ", "UTC")

        with TestClient(app=Kwik(settings=settings, api_router=api_router).app):
            pass

        assert not [message for message in loguru_messages if TIME_ZONE_WARNING in message]

    def test_lifespan_warns_on_non_utc_database(
        self, settings: BaseKwikSettings, loguru_messages: list[str], monkeypatch: pytest.MonkeyPatch
    ) -> None:
        """A database session in another time zone logs one warning that names the time zone."""
        monkeypatch.setenv("PGTZ", NON_UTC_TIME_ZONE)

        with TestClient(app=Kwik(settings=settings, api_router=api_router).app):
            pass

        warnings = [message for message in loguru_messages if TIME_ZONE_WARNING in message]
        assert len(warnings) == 1
        assert NON_UTC_TIME_ZONE in warnings[0]

    def test_lifespan_continues_when_database_unreachable(
        self, settings: BaseKwikSettings, loguru_messages: list[str]
    ) -> None:
        """An unreachable database does not stop start-up: the check is logged at debug level only, without secrets."""
        unreachable = BaseKwikSettings.model_validate(
            {
                **settings.model_dump(),
                "SQLALCHEMY_DATABASE_URI": "",
                "POSTGRES_PORT": UNREACHABLE_PORT,
                "POSTGRES_PASSWORD": KNOWN_DB_PASSWORD,
            },
        )

        with TestClient(app=Kwik(settings=unreachable, api_router=api_router).app):
            pass

        log = "\n".join(loguru_messages)
        assert TIME_ZONE_WARNING not in log
        assert "Could not read the database time zone" in log
        assert KNOWN_DB_PASSWORD not in log

    def test_lifespan_continues_on_a_programming_error(
        self, settings: BaseKwikSettings, loguru_messages: list[str], monkeypatch: pytest.MonkeyPatch
    ) -> None:
        """A connection error other than `OperationalError` (an unknown URL option) does not stop start-up either."""
        invalid = BaseKwikSettings.model_validate(
            {
                **settings.model_dump(),
                "SQLALCHEMY_DATABASE_URI": f"{settings.SQLALCHEMY_DATABASE_URI}?{UNKNOWN_OPTION}",
            },
        )
        engines: list[Engine] = []

        def recording_create_engine(settings: BaseKwikSettings) -> Engine:
            engines.append(create_engine(settings))
            monkeypatch.setattr(engines[-1], "dispose", MagicMock(wraps=engines[-1].dispose))
            return engines[-1]

        monkeypatch.setattr("kwik.applications.kwik.create_engine", recording_create_engine)

        with TestClient(app=Kwik(settings=invalid, api_router=api_router).app):
            pass

        log = "\n".join(loguru_messages)
        assert "Could not read the database time zone" in log
        assert TIME_ZONE_WARNING not in log
        engines[0].dispose.assert_called_once()

    def test_lifespan_continues_when_the_check_times_out(
        self, settings: BaseKwikSettings, loguru_messages: list[str], monkeypatch: pytest.MonkeyPatch
    ) -> None:
        """A check that does not answer within its bound is abandoned, logged at debug level, and start-up continues."""
        monkeypatch.setattr("kwik.applications._time_zone.TIME_ZONE_CHECK_TIMEOUT_SECONDS", SHORT_BOUND_SECONDS)
        monkeypatch.setattr(
            "kwik.applications._time_zone._read_database_time_zone",
            lambda _engine: time.sleep(SLOW_CHECK_SECONDS),
        )
        started = time.monotonic()

        with TestClient(app=Kwik(settings=settings, api_router=api_router).app):
            elapsed = time.monotonic() - started

        assert elapsed < SLOW_CHECK_SECONDS
        assert "did not answer within" in "\n".join(loguru_messages)

    def test_check_does_not_block_the_event_loop(
        self, settings: BaseKwikSettings, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        """The check runs in a worker thread, not on the event loop that runs the lifespan."""
        threads: list[int] = []
        loop_thread = threading.get_ident()

        def recording_read(_engine: Engine) -> str:
            threads.append(threading.get_ident())
            return "UTC"

        monkeypatch.setattr("kwik.applications._time_zone._read_database_time_zone", recording_read)

        with TestClient(app=Kwik(settings=settings, api_router=api_router).app):
            pass

        assert threads
        assert loop_thread not in threads

    def test_lifespan_continues_on_a_sqlite_database(
        self, settings: BaseKwikSettings, loguru_messages: list[str], tmp_path: Path
    ) -> None:
        """A database that is not PostgreSQL has no `SHOW timezone` and no `connect_timeout`: the check is skipped."""
        sqlite = BaseKwikSettings.model_validate(
            {**settings.model_dump(), "SQLALCHEMY_DATABASE_URI": f"sqlite:///{tmp_path / 'kwik.db'}"},
        )

        with TestClient(app=Kwik(settings=sqlite, api_router=api_router).app):
            pass

        assert TIME_ZONE_WARNING not in "\n".join(loguru_messages)

    @pytest.mark.parametrize(
        "error",
        [
            OperationalError("statement", {}, Exception("")),
            OperationalError("statement", {}, Exception("first line\nsecond line")),
            RuntimeError("not a database error"),
            RuntimeError(""),
        ],
        ids=["empty-message", "multi-line", "other-exception", "other-empty"],
    )
    def test_lifespan_continues_on_any_error_from_the_check(
        self,
        settings: BaseKwikSettings,
        loguru_messages: list[str],
        monkeypatch: pytest.MonkeyPatch,
        error: Exception,
    ) -> None:
        """Whatever the check raises, including an error with an empty message, it is logged at debug and ignored."""

        def failing_read(_engine: Engine) -> str:
            raise error

        monkeypatch.setattr("kwik.applications._time_zone._read_database_time_zone", failing_read)

        with TestClient(app=Kwik(settings=settings, api_router=api_router).app):
            pass

        log = "\n".join(loguru_messages)
        assert "Could not read the database time zone" in log
        assert "second line" not in log

    def test_check_connection_is_bounded(self, settings: BaseKwikSettings, monkeypatch: pytest.MonkeyPatch) -> None:
        """The check's connection gives up connecting, and its statement gives up running, after a few seconds."""
        recorded: list[dict[str, object]] = []

        def recording_create_engine(*args: object, **kwargs: object) -> Engine:
            recorded.append(dict(kwargs))
            return sqlalchemy_create_engine(*args, **kwargs)

        monkeypatch.setattr("kwik.applications._time_zone.sqlalchemy_create_engine", recording_create_engine)

        with TestClient(app=Kwik(settings=settings, api_router=api_router).app):
            pass

        connect_args = recorded[0]["connect_args"]
        assert connect_args["connect_timeout"] == TIME_ZONE_CHECK_CONNECT_TIMEOUT_SECONDS
        assert "statement_timeout" in connect_args["options"]

    def test_setup_failure_disposes_the_engine(
        self, settings: BaseKwikSettings, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        """When seeding raises, the error propagates and the engine is disposed of."""
        engines: list[Engine] = []

        def recording_create_engine(settings: BaseKwikSettings) -> Engine:
            engines.append(create_engine(settings))
            monkeypatch.setattr(engines[-1], "dispose", MagicMock(wraps=engines[-1].dispose))
            return engines[-1]

        def failing_seed(_session: Session, _settings: BaseKwikSettings) -> None:
            message = "seeding failed for the test"
            raise ValueError(message)

        monkeypatch.setattr("kwik.applications.kwik.create_engine", recording_create_engine)

        with (
            pytest.raises(ValueError, match="seeding failed for the test"),
            TestClient(app=Kwik(settings=settings, api_router=api_router, seed_db=failing_seed).app),
        ):
            pass

        engines[0].dispose.assert_called_once()
