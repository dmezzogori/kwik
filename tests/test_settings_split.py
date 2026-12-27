"""ServerSettings and UploadSettings construct without a secret key; BaseKwikSettings still requires one."""

from __future__ import annotations

from typing import TYPE_CHECKING

import pytest
from pydantic import ValidationError

from kwik.settings import BaseKwikSettings, ServerSettings, UploadSettings

if TYPE_CHECKING:
    from pathlib import Path

    from pydantic_settings import BaseSettings

DEFAULT_HOST = "localhost"
DEFAULT_PORT = 8080
DEFAULT_WORKERS = 1
DEFAULT_GRACEFUL_TIMEOUT = 30
DEFAULT_LOG_LEVEL = "INFO"
DEFAULT_UPLOADS_DIR = "./uploads"
DEFAULT_UPLOADS_MAX_BYTES = 104_857_600
CONFIGURED_HOST = "0.0.0.0"  # noqa: S104
CONFIGURED_PORT = 9123
CONFIGURED_WORKERS = 4
CONFIGURED_UPLOADS_MAX_BYTES = 2048
SERVER_FIELDS = (
    "APP_ENV",
    "BACKEND_HOST",
    "BACKEND_PORT",
    "BACKEND_WORKERS",
    "BACKEND_GRACEFUL_TIMEOUT",
    "HOTRELOAD",
    "LOG_LEVEL",
    "FORWARDED_ALLOW_IPS",
    "PROXY_HEADERS",
    "PROXY_COUNT",
)
UPLOAD_FIELDS = ("UPLOADS_DIR", "UPLOADS_MAX_BYTES")
TEST_SECRET_KEY = "a-test-secret-key-of-at-least-32-bytes-long"


@pytest.mark.usefixtures("production_env")
def test_server_settings_need_no_secret_key_in_production(monkeypatch: pytest.MonkeyPatch) -> None:
    """ServerSettings builds in production without a secret key and keeps the server defaults."""
    for name in ("KWIK_BACKEND_HOST", "KWIK_BACKEND_PORT", "KWIK_BACKEND_WORKERS", "KWIK_LOG_LEVEL"):
        monkeypatch.delenv(name, raising=False)
    settings = ServerSettings()

    assert settings.APP_ENV == "production"
    assert settings.BACKEND_HOST == DEFAULT_HOST
    assert settings.BACKEND_PORT == DEFAULT_PORT
    assert settings.BACKEND_WORKERS == DEFAULT_WORKERS
    assert settings.BACKEND_GRACEFUL_TIMEOUT == DEFAULT_GRACEFUL_TIMEOUT
    assert settings.LOG_LEVEL == DEFAULT_LOG_LEVEL
    assert settings.HOTRELOAD is False


def test_server_settings_read_the_environment(production_env: pytest.MonkeyPatch) -> None:
    """ServerSettings reads the KWIK_-prefixed server variables."""
    production_env.setenv("KWIK_BACKEND_HOST", CONFIGURED_HOST)
    production_env.setenv("KWIK_BACKEND_PORT", str(CONFIGURED_PORT))
    production_env.setenv("KWIK_BACKEND_WORKERS", str(CONFIGURED_WORKERS))

    settings = ServerSettings()

    assert settings.BACKEND_HOST == CONFIGURED_HOST
    assert settings.BACKEND_PORT == CONFIGURED_PORT
    assert settings.BACKEND_WORKERS == CONFIGURED_WORKERS


def test_server_settings_fall_back_to_one_worker(production_env: pytest.MonkeyPatch) -> None:
    """A BACKEND_WORKERS of zero means one worker, as in BaseKwikSettings."""
    production_env.setenv("KWIK_BACKEND_WORKERS", "0")

    assert ServerSettings().BACKEND_WORKERS == DEFAULT_WORKERS


@pytest.mark.usefixtures("production_env")
@pytest.mark.parametrize("given", ["debug", "Debug"])
def test_the_log_level_may_be_in_lower_case(monkeypatch: pytest.MonkeyPatch, given: str) -> None:
    """The variable sets the level of the log and of the server, which read it alike."""
    monkeypatch.setenv("KWIK_LOG_LEVEL", given)

    assert ServerSettings().LOG_LEVEL == "DEBUG"


def test_upload_settings_need_no_secret_key_in_production(monkeypatch: pytest.MonkeyPatch) -> None:
    """UploadSettings builds in production without a secret key and keeps the upload defaults."""
    for name in ("KWIK_UPLOADS_DIR", "KWIK_UPLOADS_MAX_BYTES"):
        monkeypatch.delenv(name, raising=False)
    settings = UploadSettings()

    assert settings.UPLOADS_DIR == DEFAULT_UPLOADS_DIR
    assert settings.UPLOADS_MAX_BYTES == DEFAULT_UPLOADS_MAX_BYTES


def test_upload_settings_read_the_environment(production_env: pytest.MonkeyPatch, tmp_path: Path) -> None:
    """UploadSettings reads the KWIK_-prefixed upload variables."""
    production_env.setenv("KWIK_UPLOADS_DIR", str(tmp_path))
    production_env.setenv("KWIK_UPLOADS_MAX_BYTES", str(CONFIGURED_UPLOADS_MAX_BYTES))

    settings = UploadSettings()

    assert str(tmp_path) == settings.UPLOADS_DIR
    assert settings.UPLOADS_MAX_BYTES == CONFIGURED_UPLOADS_MAX_BYTES


@pytest.mark.usefixtures("production_env")
def test_base_settings_still_require_a_secret_key_in_production() -> None:
    """The full settings keep refusing production without a secret key (kwik 1.17.0)."""
    with pytest.raises(ValidationError, match="SECRET_KEY must be set in production"):
        BaseKwikSettings()


def test_base_settings_inherit_the_server_and_upload_fields() -> None:
    """BaseKwikSettings is a ServerSettings and an UploadSettings and carries their fields."""
    assert issubclass(BaseKwikSettings, ServerSettings)
    assert issubclass(BaseKwikSettings, UploadSettings)
    assert set(SERVER_FIELDS) <= set(BaseKwikSettings.model_fields)
    assert set(UPLOAD_FIELDS) <= set(BaseKwikSettings.model_fields)
    assert set(ServerSettings.model_fields) == set(SERVER_FIELDS)
    assert set(UploadSettings.model_fields) == set(UPLOAD_FIELDS)


@pytest.mark.parametrize("settings_class", [ServerSettings, BaseKwikSettings])
@pytest.mark.parametrize(
    ("app_env", "workers", "hotreload", "expected"),
    [
        ("development", None, None, True),
        ("development", None, "false", False),
        ("development", str(CONFIGURED_WORKERS), None, False),
        ("development", str(CONFIGURED_WORKERS), "true", False),
        ("production", None, None, False),
        ("production", None, "true", False),
    ],
)
def test_hotreload_derivation(  # noqa: PLR0913
    monkeypatch: pytest.MonkeyPatch,
    settings_class: type[BaseSettings],
    app_env: str,
    workers: str | None,
    hotreload: str | None,
    *,
    expected: bool,
) -> None:
    """HOTRELOAD is off with several workers or outside development, and on by default otherwise."""
    monkeypatch.setenv("KWIK_APP_ENV", app_env)
    monkeypatch.setenv("KWIK_SECRET_KEY", TEST_SECRET_KEY)
    for name, value in (("KWIK_BACKEND_WORKERS", workers), ("KWIK_HOTRELOAD", hotreload)):
        if value is None:
            monkeypatch.delenv(name, raising=False)
        else:
            monkeypatch.setenv(name, value)

    assert settings_class().HOTRELOAD is expected
