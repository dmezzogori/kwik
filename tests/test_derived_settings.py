"""The settings that kwik derives from others count the defaults of a subclass like values of the environment."""

from __future__ import annotations

import json
from typing import TYPE_CHECKING, ClassVar, Literal

import pytest
from pydantic import (
    AliasChoices,
    AliasPath,
    Field,
    RedisDsn,
    SecretStr,
    ValidationError,
    ValidationInfo,
    field_validator,
)
from pydantic_settings import InitSettingsSource
from sqlalchemy.engine import make_url

from kwik.settings import REDACTED, SECRET_KEY_MIN_BYTES, BaseKwikSettings, ServerSettings, redacted_settings_dump

if TYPE_CHECKING:
    from pathlib import Path

    from pydantic_settings import BaseSettings, PydanticBaseSettingsSource, SettingsConfigDict

STRONG_KEY = "k" * SECRET_KEY_MIN_BYTES
SEVERAL_WORKERS = 4
ONE_WORKER = 1
OTHER_URI = "postgresql+psycopg://reader:other@replica:6432/shop"
GIVEN_URI = "postgresql+psycopg://given:given@given:5432/given"
KWIK_URI = "postgresql+psycopg://postgres:root@db:5432/db"
SHOP_URI = "postgresql+psycopg://clerk:s3cret@db.internal:6432/shop"
WEEK_MINUTES = 10_080
HOUR_MINUTES = 60
SESSION_MINUTES = 15
SHORT_MINUTES = 5
# Each of the characters that a URI knows, and a `%` with and without the digits of an escape.
ODD_TEXT = "a@b/c:d?e#f[g]h%i%41j +&=é€"
WORKERS_WARNING = "each of the 4 workers generates its own"


@pytest.fixture(autouse=True)
def _no_settings_in_the_environment(monkeypatch: pytest.MonkeyPatch) -> None:
    """Leave the values to the classes of the tests."""
    fields = ("APP_ENV", "BACKEND_WORKERS", "HOTRELOAD", "DEBUG", "SQLALCHEMY_DATABASE_URI", "SECRET_KEY")
    parts = ("USER", "PASSWORD", "SERVER", "PORT", "DB")
    lifetimes = ("ACCESS_TOKEN_EXPIRE_MINUTES", "SESSION_ACCESS_TOKEN_EXPIRE_MINUTES")
    for name in (*fields, *lifetimes, *(f"POSTGRES_{part}" for part in parts)):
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

    @pytest.mark.parametrize("config", [{}, {"validate_default": False}, {"frozen": True}])
    def test_what_wins(self, monkeypatch: pytest.MonkeyPatch, tmp_path: Path, config: SettingsConfigDict) -> None:
        """A given URI, then a given part, then the URI of the class, then its parts; an empty URI is none."""

        class UriSettings(ShopSettings):
            SQLALCHEMY_DATABASE_URI: str = OTHER_URI

            model_config = config

        dotenv = tmp_path / ".env"
        dotenv.write_text("KWIK_POSTGRES_SERVER=db.test\n")

        assert UriSettings().SQLALCHEMY_DATABASE_URI == OTHER_URI
        assert SHOP_URI == UriSettings(POSTGRES_USER="clerk").SQLALCHEMY_DATABASE_URI
        assert SHOP_URI.replace("db.internal", "db.test") == UriSettings(_env_file=dotenv).SQLALCHEMY_DATABASE_URI
        assert ShopSettings(SQLALCHEMY_DATABASE_URI="").SQLALCHEMY_DATABASE_URI == SHOP_URI
        monkeypatch.setenv("KWIK_POSTGRES_SERVER", "db.production")
        assert SHOP_URI.replace("db.internal", "db.production") == UriSettings().SQLALCHEMY_DATABASE_URI
        assert UriSettings(SQLALCHEMY_DATABASE_URI=GIVEN_URI).SQLALCHEMY_DATABASE_URI == GIVEN_URI
        monkeypatch.setenv("KWIK_SQLALCHEMY_DATABASE_URI", GIVEN_URI)
        assert UriSettings().SQLALCHEMY_DATABASE_URI == GIVEN_URI

    @pytest.mark.parametrize("config", [{}, {"validate_default": False}, {"frozen": True}, {"case_sensitive": False}])
    def test_a_part_as_an_argument_wins_over_a_uri_from_elsewhere(
        self, monkeypatch: pytest.MonkeyPatch, tmp_path: Path, config: SettingsConfigDict
    ) -> None:
        """An argument wins over the environment for every field, and a part names the database as the URI does."""

        class UriSettings(ShopSettings):
            SQLALCHEMY_DATABASE_URI: str = OTHER_URI

            model_config = config

        dotenv = tmp_path / ".env"
        dotenv.write_text(f"KWIK_SQLALCHEMY_DATABASE_URI={GIVEN_URI}\n")
        built = SHOP_URI.replace("/shop", "/test")

        assert UriSettings(_env_file=dotenv).SQLALCHEMY_DATABASE_URI == GIVEN_URI
        assert built == UriSettings(_env_file=dotenv, POSTGRES_DB="test").SQLALCHEMY_DATABASE_URI
        monkeypatch.setenv("KWIK_SQLALCHEMY_DATABASE_URI", GIVEN_URI)
        assert UriSettings().SQLALCHEMY_DATABASE_URI == GIVEN_URI
        assert built == UriSettings(POSTGRES_DB="test").SQLALCHEMY_DATABASE_URI
        assert built == UriSettings.model_validate({"POSTGRES_DB": "test"}).SQLALCHEMY_DATABASE_URI
        both = UriSettings(POSTGRES_DB="test", SQLALCHEMY_DATABASE_URI=OTHER_URI)
        assert both.SQLALCHEMY_DATABASE_URI == OTHER_URI
        # The other parts come from where they came from before.
        monkeypatch.setenv("KWIK_POSTGRES_SERVER", "db.test")
        assert built.replace("db.internal", "db.test") == UriSettings(POSTGRES_DB="test").SQLALCHEMY_DATABASE_URI

    def test_a_part_as_an_argument_under_other_names(self, monkeypatch: pytest.MonkeyPatch) -> None:
        """The names of a class count for the arguments too, and so do the keys of one variable."""

        class AliasSettings(ShopSettings):
            POSTGRES_SERVER: str = Field("db.internal", validation_alias=AliasChoices("DATABASE_HOST", "PGHOST"))
            SQLALCHEMY_DATABASE_URI: str = Field(OTHER_URI, validation_alias=AliasChoices("DATABASE_URL", "PGURL"))

        class PathSettings(ShopSettings):
            POSTGRES_SERVER: str = Field("db.internal", validation_alias=AliasPath("DATABASE", "host"))
            SQLALCHEMY_DATABASE_URI: str = Field(OTHER_URI, validation_alias=AliasPath("DATABASE", "url"))

        built = SHOP_URI.replace("db.internal", "db.test")
        monkeypatch.setenv("PGURL", GIVEN_URI)
        monkeypatch.setenv("DATABASE", json.dumps({"url": GIVEN_URI}))

        assert AliasSettings().SQLALCHEMY_DATABASE_URI == GIVEN_URI
        assert built == AliasSettings(PGHOST="db.test").SQLALCHEMY_DATABASE_URI
        assert AliasSettings(PGHOST="db.test", PGURL=OTHER_URI).SQLALCHEMY_DATABASE_URI == OTHER_URI
        assert PathSettings().SQLALCHEMY_DATABASE_URI == GIVEN_URI
        assert built == PathSettings(DATABASE={"host": "db.test"}).SQLALCHEMY_DATABASE_URI

    @pytest.mark.parametrize(
        ("config", "read", "ignored"),
        [
            ({}, ["DATABASE_NAME"], ["POSTGRES_DB"]),
            ({"validate_by_name": True}, ["DATABASE_NAME", "POSTGRES_DB"], []),
            ({"populate_by_name": True}, ["DATABASE_NAME", "POSTGRES_DB"], []),
            ({"validate_by_name": True, "validate_by_alias": False}, ["POSTGRES_DB"], ["DATABASE_NAME"]),
        ],
    )
    def test_an_argument_counts_under_the_names_that_the_class_reads(
        self, monkeypatch: pytest.MonkeyPatch, config: SettingsConfigDict, read: list[str], ignored: list[str]
    ) -> None:
        """Under another name it does not reach the field, so it does not name the database either."""

        class AliasSettings(ShopSettings):
            POSTGRES_DB: str = Field("shop", validation_alias="DATABASE_NAME")

            model_config = config

        monkeypatch.setenv("KWIK_SQLALCHEMY_DATABASE_URI", GIVEN_URI)
        built = SHOP_URI.replace("/shop", "/test")

        assert [AliasSettings(**{name: "test"}).SQLALCHEMY_DATABASE_URI for name in read] == [built] * len(read)
        for name in ignored:
            assert AliasSettings(**{name: "test"}).SQLALCHEMY_DATABASE_URI == GIVEN_URI

    def test_a_part_that_is_a_constant_of_the_class(self, monkeypatch: pytest.MonkeyPatch) -> None:
        """It is no field, so nothing from outside changes it, and it goes into the URI that kwik builds."""

        class ConstantSettings(ShopSettings):
            POSTGRES_DB: ClassVar[str] = "constant"

        built = SHOP_URI.replace("/shop", "/constant")

        assert built == ConstantSettings().SQLALCHEMY_DATABASE_URI
        monkeypatch.setenv("KWIK_SQLALCHEMY_DATABASE_URI", GIVEN_URI)
        assert ConstantSettings().SQLALCHEMY_DATABASE_URI == GIVEN_URI
        assert ConstantSettings(POSTGRES_DB="test").SQLALCHEMY_DATABASE_URI == GIVEN_URI
        assert built.replace("clerk", "other") == ConstantSettings(POSTGRES_USER="other").SQLALCHEMY_DATABASE_URI

    def test_the_sources_of_a_class_keep_their_order(self, monkeypatch: pytest.MonkeyPatch) -> None:
        """A class that puts the environment before the arguments does so here too; one with a source more has it."""

        class EnvironmentFirst(ShopSettings):
            @classmethod
            def settings_customise_sources(
                cls,
                settings_cls: type[BaseSettings],  # noqa: ARG003
                init_settings: PydanticBaseSettingsSource,
                env_settings: PydanticBaseSettingsSource,
                **_others: PydanticBaseSettingsSource,
            ) -> tuple[PydanticBaseSettingsSource, ...]:
                return env_settings, init_settings

        class OwnSource(ShopSettings):
            @classmethod
            def settings_customise_sources(
                cls,
                settings_cls: type[BaseSettings],
                init_settings: PydanticBaseSettingsSource,
                **_others: PydanticBaseSettingsSource,
            ) -> tuple[PydanticBaseSettingsSource, ...]:
                return init_settings, InitSettingsSource(settings_cls, {"SQLALCHEMY_DATABASE_URI": GIVEN_URI})

        monkeypatch.setenv("KWIK_SQLALCHEMY_DATABASE_URI", OTHER_URI)

        assert EnvironmentFirst(POSTGRES_DB="test").SQLALCHEMY_DATABASE_URI == OTHER_URI
        assert OwnSource().SQLALCHEMY_DATABASE_URI == GIVEN_URI
        assert SHOP_URI.replace("/shop", "/test") == OwnSource(POSTGRES_DB="test").SQLALCHEMY_DATABASE_URI

    @pytest.mark.parametrize(
        "parts", [{"host": "db.test"}, {"host": "db.test", "url": ""}, {"host": "db.test", "a": 1}]
    )
    def test_what_wins_in_one_variable(self, monkeypatch: pytest.MonkeyPatch, parts: dict[str, object]) -> None:
        """A class may read the URI and the parts from the keys of one variable in JSON: each key counts for itself."""

        class PathSettings(ShopSettings):
            POSTGRES_SERVER: str = Field("db.internal", validation_alias=AliasPath("DATABASE", "host"))
            SQLALCHEMY_DATABASE_URI: str = Field(OTHER_URI, validation_alias=AliasPath("DATABASE", "url"))

        assert PathSettings().SQLALCHEMY_DATABASE_URI == OTHER_URI
        monkeypatch.setenv("DATABASE", json.dumps({"timeout": 1}))
        assert PathSettings().SQLALCHEMY_DATABASE_URI == OTHER_URI
        monkeypatch.setenv("DATABASE", json.dumps(parts))
        assert SHOP_URI.replace("db.internal", "db.test") == PathSettings().SQLALCHEMY_DATABASE_URI
        monkeypatch.setenv("DATABASE", json.dumps({**parts, "url": GIVEN_URI}))
        assert PathSettings().SQLALCHEMY_DATABASE_URI == GIVEN_URI

    def test_a_place_in_a_list_is_left_alone(self) -> None:
        """An empty URI cannot be put there: the URI of the class counts, and the other values stay."""

        class ListSettings(ShopSettings):
            POSTGRES_SERVER: str = Field("db.internal", validation_alias=AliasPath("DATABASE", 0))
            SQLALCHEMY_DATABASE_URI: str = Field(OTHER_URI, validation_alias=AliasPath("DATABASE", 1))

        class ChoiceSettings(ListSettings):
            SQLALCHEMY_DATABASE_URI: str = Field(
                OTHER_URI, validation_alias=AliasChoices(AliasPath("DATABASE", 1), "DATABASE_URL")
            )

        settings = ListSettings(DATABASE=["db.test"])

        assert settings.POSTGRES_SERVER == "db.test"
        assert settings.SQLALCHEMY_DATABASE_URI == OTHER_URI
        # It has another name, which can say so.
        built = ChoiceSettings(DATABASE=["db.test"]).SQLALCHEMY_DATABASE_URI
        assert built == SHOP_URI.replace("db.internal", "db.test")

    def test_what_wins_under_other_names(self, monkeypatch: pytest.MonkeyPatch) -> None:
        """A class may read the fields from variables with names of their own, or have a secret URI."""

        class AliasSettings(ShopSettings):
            POSTGRES_SERVER: str = Field("db.internal", validation_alias=AliasChoices("DATABASE_HOST", "PGHOST"))
            SQLALCHEMY_DATABASE_URI: SecretStr = Field(SecretStr(OTHER_URI), validation_alias="DATABASE_URL")

        assert AliasSettings().SQLALCHEMY_DATABASE_URI.get_secret_value() == OTHER_URI
        monkeypatch.setenv("PGHOST", "db.test")
        built = SHOP_URI.replace("db.internal", "db.test")
        assert AliasSettings().SQLALCHEMY_DATABASE_URI.get_secret_value() == built
        monkeypatch.setenv("DATABASE_URL", GIVEN_URI)
        assert AliasSettings().SQLALCHEMY_DATABASE_URI.get_secret_value() == GIVEN_URI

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

    @pytest.mark.parametrize(
        ("part", "value", "written"),
        [
            ("USER", "a@b?c#d[e] %zz+é", "a@b?c#d[e] %zz+é"),
            ("USER", "a%2Fb", "a%2Fb"),
            ("USER", "a/b%20c", "a%2Fb%2520c"),
            ("USER", "a:b", "a%3Ab"),
            ("PASSWORD", "a/b:c?d#e[f] %zz+é", "a/b:c?d#e[f] %zz+é"),
            ("PASSWORD", "p%40ss", "p%40ss"),
            ("PASSWORD", "p@ss/word", "p%40ss%2Fword"),
            ("PASSWORD", "p@ss%40", "p%40ss%2540"),
            ("DB", "a@b/c:d#e[f] %zz+é", "a@b/c:d#e[f] %zz+é"),
            ("DB", "a%3Fb", "a%3Fb"),
            ("DB", "shop?", "shop?"),
            ("DB", "shop?sslmode=require&options=-c%20jit%3Doff", "shop?sslmode=require&options=-c%20jit%3Doff"),
        ],
    )
    def test_a_part_is_encoded_only_where_it_would_break_the_uri(self, part: str, value: str, written: str) -> None:
        """Another part goes into the URI as it is, so one that is already percent-encoded is still decoded."""
        values = {"USER": "clerk", "PASSWORD": "s3cret", "DB": "shop", part: written}
        expected = "postgresql+psycopg://{USER}:{PASSWORD}@db.internal:6432/{DB}".format_map(values)

        assert expected == ShopSettings(**{f"POSTGRES_{part}": value}).SQLALCHEMY_DATABASE_URI

    def test_sqlalchemy_reads_the_parts_as_they_were_given(self) -> None:
        """Also with every special character in the user and in a secret password."""

        class SecretSettings(ShopSettings):
            POSTGRES_PASSWORD: SecretStr = SecretStr(ODD_TEXT)

        url = make_url(SecretSettings(POSTGRES_USER=ODD_TEXT).SQLALCHEMY_DATABASE_URI)

        assert url.set(username="clerk", password="s3cret") == make_url(SHOP_URI)
        assert (url.username, url.password) == (ODD_TEXT, ODD_TEXT)

    @pytest.mark.parametrize(
        ("value", "database", "options"),
        [
            ("shop?sslmode=require", "shop", {"sslmode": "require"}),
            ("shop?", "shop", {}),
            ("shop%3F", "shop?", {}),
        ],
    )
    def test_what_follows_the_name_of_the_database_are_options(
        self, value: str, database: str, options: dict[str, str]
    ) -> None:
        """There is no field for them, so they are given with the name; a `?` in the name itself is encoded."""
        url = make_url(ShopSettings(POSTGRES_DB=value).SQLALCHEMY_DATABASE_URI)

        assert (url.database, dict(url.query)) == (database, options)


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


class TestConfigOfTheClass:
    """The derived values do not depend on how a class configures pydantic."""

    @pytest.mark.parametrize("config", [{"frozen": True}, {"validate_default": False}])
    @pytest.mark.parametrize("given", [{}, {"EXPOSE_DOCS": True, "HOTRELOAD": False, "DEBUG": True}])
    def test_all_of_them(self, config: SettingsConfigDict, given: dict[str, bool]) -> None:
        """They are those of a class with the configuration of kwik."""

        class ConfiguredSettings(BaseKwikSettings):
            model_config = config

        class ConfiguredProduction(ProductionSettings):
            model_config = config

        assert ConfiguredSettings(**given).model_dump() == BaseKwikSettings(**given).model_dump()
        assert ConfiguredProduction(**given).model_dump() == ProductionSettings(**given).model_dump()


class TestCodeOfTheClass:
    """The validators and the factories of a class see a value in each field that 1.x has, and may change it."""

    def test_they_read_the_values(self) -> None:
        """For example for the lifetime of a cookie."""

        class CookieSettings(BaseKwikSettings):
            COOKIE_MINUTES: int = Field(default_factory=lambda data: data["ACCESS_TOKEN_EXPIRE_MINUTES"])
            WATCHES: bool = False
            COOKIE_NAME: str = "cookie"

            @field_validator("COOKIE_NAME")
            @classmethod
            def name_the_lifetime(cls, v: str, info: ValidationInfo) -> str:
                return f"{v}-{info.data['ACCESS_TOKEN_EXPIRE_MINUTES']}"

            @field_validator("WATCHES")
            @classmethod
            def follow_hotreload(cls, _v: object, info: ValidationInfo) -> object:
                return info.data["HOTRELOAD"]

        settings = CookieSettings()

        assert settings.COOKIE_MINUTES == WEEK_MINUTES
        assert f"cookie-{WEEK_MINUTES}" == settings.COOKIE_NAME
        assert settings.WATCHES is True

    def test_what_they_change_counts(self) -> None:
        """A limit on the lifetimes of the tokens holds for the defaults of kwik too."""

        class LimitedSettings(BaseKwikSettings):
            @field_validator("ACCESS_TOKEN_EXPIRE_MINUTES", "SESSION_ACCESS_TOKEN_EXPIRE_MINUTES")
            @classmethod
            def limit_the_lifetime(cls, v: int) -> int:
                return min(v, SHORT_MINUTES)

            @field_validator("HOTRELOAD")
            @classmethod
            def never_reload(cls, _v: object) -> bool:
                return False

        settings = LimitedSettings()

        assert settings.ACCESS_TOKEN_EXPIRE_MINUTES == SHORT_MINUTES
        assert settings.SESSION_ACCESS_TOKEN_EXPIRE_MINUTES == SHORT_MINUTES
        assert settings.HOTRELOAD is False

    def test_a_class_shows_its_defaults(self) -> None:
        """Without settings being made."""
        assert BaseKwikSettings.model_fields["ACCESS_TOKEN_EXPIRE_MINUTES"].default == WEEK_MINUTES
        assert BaseKwikSettings.model_construct().SESSION_ACCESS_TOKEN_EXPIRE_MINUTES == SESSION_MINUTES
        assert BaseKwikSettings.model_construct().HOTRELOAD is True


class TestTokenLifetimes:
    """An access token of an auth session has a lifetime of its own."""

    @staticmethod
    def lifetimes(settings: BaseKwikSettings) -> tuple[int, int]:
        """Return the minutes of a token without a session and of one with a session."""
        return settings.ACCESS_TOKEN_EXPIRE_MINUTES, settings.SESSION_ACCESS_TOKEN_EXPIRE_MINUTES

    def test_the_default_of_a_session_is_short(self) -> None:
        """A refresh renews such a token."""
        assert self.lifetimes(BaseKwikSettings()) == (WEEK_MINUTES, SESSION_MINUTES)

    @pytest.mark.parametrize("name", ["ACCESS_TOKEN_EXPIRE_MINUTES", "SESSION_ACCESS_TOKEN_EXPIRE_MINUTES"])
    def test_one_that_is_given_leaves_the_other(self, monkeypatch: pytest.MonkeyPatch, name: str) -> None:
        """In the environment, as an argument, or as the default of a class."""
        given = {"ACCESS_TOKEN_EXPIRE_MINUTES": WEEK_MINUTES, "SESSION_ACCESS_TOKEN_EXPIRE_MINUTES": SESSION_MINUTES}
        expected = tuple((given | {name: HOUR_MINUTES}).values())
        of_a_class = type("LifetimeSettings", (BaseKwikSettings,), {"__annotations__": {name: int}, name: HOUR_MINUTES})

        assert self.lifetimes(of_a_class()) == expected
        assert self.lifetimes(BaseKwikSettings(**{name: HOUR_MINUTES})) == expected
        monkeypatch.setenv(f"KWIK_{name}", str(HOUR_MINUTES))
        assert self.lifetimes(BaseKwikSettings()) == expected

    def test_they_are_plain_numbers(self) -> None:
        """A dump has them, also the one that is logged, and settings made from it are the same."""
        settings = BaseKwikSettings()

        assert BaseKwikSettings(**settings.model_dump()) == settings
        assert BaseKwikSettings.model_validate_json(settings.model_dump_json()) == settings
        assert redacted_settings_dump(settings)["SESSION_ACCESS_TOKEN_EXPIRE_MINUTES"] == SESSION_MINUTES


class TestRefusedValues:
    """Values that cannot be meant are refused when the settings are made."""

    @pytest.mark.parametrize("minutes", ["0", "-5"])
    @pytest.mark.parametrize("name", ["ACCESS_TOKEN_EXPIRE_MINUTES", "SESSION_ACCESS_TOKEN_EXPIRE_MINUTES"])
    def test_an_access_token_lives_for_some_time(
        self, monkeypatch: pytest.MonkeyPatch, name: str, minutes: str
    ) -> None:
        """With another lifetime every token would be born expired."""
        monkeypatch.setenv(f"KWIK_{name}", minutes)

        with pytest.raises(ValidationError, match=rf"\n{name}\n"):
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

    @pytest.mark.parametrize("password", ["p@ss/word", "p%40ss", "p/ss:w?rd#", ODD_TEXT])
    def test_a_password_with_special_characters(self, password: str) -> None:
        """It is hidden as a whole, as it was given and as it stands in the URI."""
        dump = redacted_settings_dump(ShopSettings(POSTGRES_PASSWORD=password))

        assert dump["POSTGRES_PASSWORD"] == REDACTED
        assert dump["SQLALCHEMY_DATABASE_URI"] == SHOP_URI.replace("s3cret", REDACTED)

    @pytest.mark.parametrize("user", ["clerk@shop", "clerk?", "clerk#1", "clerk:/@"])
    @pytest.mark.parametrize("password", ["s3cret", "s3cret@/", "s3cret%40"])
    def test_a_password_after_a_name_with_special_characters(self, user: str, password: str) -> None:
        """The name can have an @ of its own, and the password is hidden all the same."""
        settings = ShopSettings(POSTGRES_USER=user, POSTGRES_PASSWORD=password)

        logged = redacted_settings_dump(settings)["SQLALCHEMY_DATABASE_URI"]

        assert "s3cret" in settings.SQLALCHEMY_DATABASE_URI
        assert "s3cret" not in logged
        assert logged.endswith(f"{REDACTED}@db.internal:6432/shop")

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
