"""The settings that kwik derives from others count the defaults of a subclass like values of the environment."""

from __future__ import annotations

from typing import TYPE_CHECKING, Literal

import pytest
from pydantic import Field, RedisDsn, SecretStr, ValidationError, field_validator

from kwik.settings import REDACTED, SECRET_KEY_MIN_BYTES, BaseKwikSettings, ServerSettings, redacted_settings_dump

if TYPE_CHECKING:
    from pydantic_settings import BaseSettings

STRONG_KEY = "k" * SECRET_KEY_MIN_BYTES
SEVERAL_WORKERS = 4
ONE_WORKER = 1
OTHER_URI = "postgresql+psycopg://reader:other@replica:6432/shop"
GIVEN_URI = "postgresql+psycopg://given:given@given:5432/given"
KWIK_URI = "postgresql+psycopg://postgres:root@db:5432/db"
SHOP_URI = "postgresql+psycopg://clerk:s3cret@db.internal:6432/shop"
WORKERS_WARNING = "each of the 4 workers generates its own"


@pytest.fixture(autouse=True)
def _no_settings_in_the_environment(monkeypatch: pytest.MonkeyPatch) -> None:
    """Leave the values to the classes of the tests."""
    fields = ("APP_ENV", "BACKEND_WORKERS", "HOTRELOAD", "DEBUG", "SQLALCHEMY_DATABASE_URI", "SECRET_KEY")
    parts = ("USER", "PASSWORD", "SERVER", "PORT", "DB")
    for name in (*fields, *(f"POSTGRES_{part}" for part in parts)):
        monkeypatch.delenv(f"KWIK_{name}", raising=False)


class ShopSettings(BaseKwikSettings):
    """The settings of an application that gives its database as defaults."""

    POSTGRES_USER: str = "clerk"
    POSTGRES_PASSWORD: str = "s3cret"
    POSTGRES_SERVER: str = "db.internal"
    POSTGRES_PORT: str = "6432"
    POSTGRES_DB: str = "shop"


class ProductionSettings(BaseKwikSettings):
    """The settings of an application that is in production unless told otherwise."""

    APP_ENV: Literal["production", "development"] = "production"
    SECRET_KEY: str = STRONG_KEY
    DEBUG: bool = True


class ProductionServer(ServerSettings):
    """Server settings with the same default."""

    APP_ENV: Literal["production", "development"] = "production"


class TestDatabaseUri:
    """`SQLALCHEMY_DATABASE_URI` is built from the `POSTGRES_*` fields."""

    def test_defaults_of_a_subclass_are_used(self) -> None:
        """All of them, and those of kwik without a subclass."""
        assert ShopSettings().SQLALCHEMY_DATABASE_URI == SHOP_URI
        assert BaseKwikSettings().SQLALCHEMY_DATABASE_URI == KWIK_URI

    def test_the_environment_wins_over_them(self, monkeypatch: pytest.MonkeyPatch) -> None:
        """As for the field itself."""
        monkeypatch.setenv("KWIK_POSTGRES_SERVER", "db.test")

        assert SHOP_URI.replace("db.internal", "db.test") == ShopSettings().SQLALCHEMY_DATABASE_URI

    def test_a_given_uri_wins(self, monkeypatch: pytest.MonkeyPatch) -> None:
        """From an argument, the environment or, now, the default of a subclass; an empty one is none."""

        class UriSettings(ShopSettings):
            SQLALCHEMY_DATABASE_URI: str = OTHER_URI

        assert UriSettings().SQLALCHEMY_DATABASE_URI == OTHER_URI
        assert UriSettings(SQLALCHEMY_DATABASE_URI=GIVEN_URI).SQLALCHEMY_DATABASE_URI == GIVEN_URI
        assert ShopSettings(SQLALCHEMY_DATABASE_URI="").SQLALCHEMY_DATABASE_URI == SHOP_URI
        monkeypatch.setenv("KWIK_SQLALCHEMY_DATABASE_URI", GIVEN_URI)
        assert UriSettings().SQLALCHEMY_DATABASE_URI == GIVEN_URI

    def test_the_final_values_of_the_fields_count(self, monkeypatch: pytest.MonkeyPatch) -> None:
        """Whatever gives them: a factory, another name in the environment, a validator, or a secret type."""

        class OtherSettings(ShopSettings):
            POSTGRES_USER: str = Field(default_factory=lambda: "clerk")
            POSTGRES_PASSWORD: SecretStr = SecretStr("s3cret")
            POSTGRES_SERVER: str = Field("localhost", validation_alias="DATABASE_HOST")
            POSTGRES_DB: str = "SHOP"

            @field_validator("POSTGRES_DB")
            @classmethod
            def lower(cls, v: str) -> str:
                return v.lower()

        monkeypatch.setenv("DATABASE_HOST", "db.internal")

        assert OtherSettings().SQLALCHEMY_DATABASE_URI == SHOP_URI

    def test_a_validator_of_the_uri_gets_the_built_one(self) -> None:
        """An application can still change what kwik builds."""

        class SslSettings(ShopSettings):
            @field_validator("SQLALCHEMY_DATABASE_URI")
            @classmethod
            def require_ssl(cls, v: str) -> str:
                return f"{v}?sslmode=require"

        assert f"{SHOP_URI}?sslmode=require" == SslSettings().SQLALCHEMY_DATABASE_URI

    def test_an_invalid_part_is_named_alone(self) -> None:
        """The URI adds no error of its own."""
        with pytest.raises(ValidationError) as caught:
            BaseKwikSettings(POSTGRES_USER=object())

        assert [error["loc"] for error in caught.value.errors()] == [("POSTGRES_USER",)]


class TestProduction:
    """What depends on `APP_ENV`."""

    def test_a_default_of_production_switches_debug_off(self) -> None:
        """Also a `DEBUG` that is itself a default of the subclass."""
        settings = ProductionSettings()

        assert settings.DEBUG is False
        assert settings.HOTRELOAD is False
        assert settings.EXPOSE_DOCS is False
        assert ProductionServer().HOTRELOAD is False

    def test_development_given_from_outside_wins_over_the_default(self, monkeypatch: pytest.MonkeyPatch) -> None:
        """The defaults of the subclass for development count then."""
        monkeypatch.setenv("KWIK_APP_ENV", "development")

        settings = ProductionSettings()

        assert settings.DEBUG is True
        assert settings.HOTRELOAD is True


class TestHotreload:
    """`HOTRELOAD` is on in development with one worker, unless it is given."""

    @pytest.mark.parametrize("base", [ServerSettings, BaseKwikSettings])
    def test_defaults_of_a_subclass_count(self, base: type[BaseSettings]) -> None:
        """That of the workers, and that of the field itself, also when it equals the one of kwik."""

        class WorkerSettings(base):
            BACKEND_WORKERS: int = SEVERAL_WORKERS

        class ColdSettings(base):
            HOTRELOAD: bool = False

        assert base().HOTRELOAD is True
        assert WorkerSettings().HOTRELOAD is False
        assert ColdSettings().HOTRELOAD is False
        assert ColdSettings(HOTRELOAD=True).HOTRELOAD is True


class TestRefusedValues:
    """Values that cannot be meant are refused when the settings are made."""

    @pytest.mark.parametrize("minutes", ["0", "-5"])
    def test_an_access_token_lives_for_some_time(self, monkeypatch: pytest.MonkeyPatch, minutes: str) -> None:
        """With another lifetime every token would be born expired."""
        monkeypatch.setenv("KWIK_ACCESS_TOKEN_EXPIRE_MINUTES", minutes)

        with pytest.raises(ValidationError, match="ACCESS_TOKEN_EXPIRE_MINUTES"):
            BaseKwikSettings()

    @pytest.mark.parametrize("workers", ["four", "-2", "2.5"])
    def test_the_workers_are_a_number(self, monkeypatch: pytest.MonkeyPatch, workers: str) -> None:
        """Instead of one worker without a word."""
        monkeypatch.setenv("KWIK_BACKEND_WORKERS", workers)

        with pytest.raises(ValidationError, match="BACKEND_WORKERS"):
            ServerSettings()


class TestGeneratedKey:
    """Without a `SECRET_KEY` each process generates its own."""

    def test_several_workers_are_warned(self, loguru_messages: list[str]) -> None:
        """A token works on one of them only."""
        BaseKwikSettings(BACKEND_WORKERS=SEVERAL_WORKERS)

        assert [message for message in loguru_messages if WORKERS_WARNING in message]

    def test_nobody_else_is(self, loguru_messages: list[str]) -> None:
        """One worker, or a key that all of them have."""
        BaseKwikSettings(BACKEND_WORKERS=ONE_WORKER)
        BaseKwikSettings(BACKEND_WORKERS=SEVERAL_WORKERS, SECRET_KEY=STRONG_KEY)

        assert loguru_messages == []


class TestRedactedDump:
    """The dump of the settings that a start logs at the level DEBUG."""

    @pytest.mark.parametrize(
        ("url", "logged"),
        [
            ("https://abc123@errors.example/1", f"https://{REDACTED}@errors.example/1"),
            ("https://abc123:@api.example/v1", f"https://{REDACTED}@api.example/v1"),
            ("redis://:pw@cache:6379/0", f"redis://:{REDACTED}@cache:6379/0"),
            ("amqp://user:p@ss/word@queue/", f"amqp://user:{REDACTED}@queue/"),
            ("see https://user:pw@docs.example", f"see https://user:{REDACTED}@docs.example"),
            ("https://example.com/users?email=a@b.example", "https://example.com/users?email=a@b.example"),
            ("https://example.com/@team", "https://example.com/@team"),
        ],
    )
    def test_credentials_of_a_url(self, url: str, logged: str) -> None:
        """A name without a password is a credential too; an @ after the host is none."""

        class UrlSettings(BaseKwikSettings):
            SERVICE: str
            SERVICES: set[str]

        dump = redacted_settings_dump(UrlSettings(SERVICE=url, SERVICES={url}))

        assert dump["SERVICE"] == logged
        assert dump["SERVICES"] == [logged]

    def test_values_that_are_no_strings(self) -> None:
        """The URL types of pydantic hide their password, and other values stay what they are."""

        class CacheSettings(BaseKwikSettings):
            CACHE: RedisDsn = RedisDsn("redis://:hidden-password@cache:6379/0")
            API_TOKENS: int = 3

        dump = redacted_settings_dump(CacheSettings())

        assert dump["CACHE"] == f"redis://:{REDACTED}@cache:6379/0"
        assert dump["API_TOKENS"] == CacheSettings().API_TOKENS

    @pytest.mark.parametrize("name", ["DB_PWD", "SESSION_SALT", "PROXY_AUTH", "PARTNER_JWT", "CHAT_WEBHOOK"])
    def test_more_names_of_secrets(self, name: str) -> None:
        """Those that applications use besides the usual ones."""
        settings = BaseKwikSettings.model_validate({name: "hidden-value"})

        assert redacted_settings_dump(settings)[name] == REDACTED
