"""run() reads only server settings, so it starts in production without the secret key (kwik 1.17.0)."""

from __future__ import annotations

import os
from typing import TYPE_CHECKING
from unittest.mock import patch

import pytest
import uvicorn.config
from pydantic_settings import SettingsConfigDict

from kwik.api.api import api_router
from kwik.applications import Kwik
from kwik.applications.gunicorn import KwikGunicornApplication
from kwik.applications.run import run
from kwik.settings import BaseKwikSettings, ServerSettings

if TYPE_CHECKING:
    from pathlib import Path

    from kwik.logging import LOG_LEVELS

MODULE = "some.module"
CONFIGURED_HOST = "0.0.0.0"  # noqa: S104
CONFIGURED_PORT = 9123
CONFIGURED_WORKERS = 4
DEFAULT_GRACEFUL_TIMEOUT = 30
ENVIRONMENT_PORT = 9200
INSTANCE_PORT = 9300
ARGUMENT_PORT = 9400
SECRETS_DIR_KEY = "a-secrets-dir-key-of-at-least-32-bytes-long"


def test_run_module_in_production_without_secret_key(production_env: pytest.MonkeyPatch) -> None:
    """A module path runs under gunicorn with bind and workers from the environment, no key needed."""
    production_env.setenv("KWIK_BACKEND_HOST", CONFIGURED_HOST)
    production_env.setenv("KWIK_BACKEND_PORT", str(CONFIGURED_PORT))
    production_env.setenv("KWIK_BACKEND_WORKERS", str(CONFIGURED_WORKERS))
    production_env.delenv("KWIK_BACKEND_GRACEFUL_TIMEOUT", raising=False)

    with patch("kwik.applications.run.KwikGunicornApplication") as application:
        run(MODULE)

    app_path, options = application.call_args.args
    assert app_path == f"{MODULE}.app"
    assert options["bind"] == f"{CONFIGURED_HOST}:{CONFIGURED_PORT}"
    assert options["workers"] == CONFIGURED_WORKERS
    assert options["graceful_timeout"] == DEFAULT_GRACEFUL_TIMEOUT
    assert options["worker_class"] == "kwik.applications.uvicorn.KwikUvicornWorker"
    application.return_value.run.assert_called_once_with()


def test_run_instance_uses_its_settings(monkeypatch: pytest.MonkeyPatch) -> None:
    """A Kwik instance runs with the server options of its own settings, not of the environment."""
    monkeypatch.delenv("KWIK_APP_ENV", raising=False)
    monkeypatch.setenv("KWIK_BACKEND_PORT", str(ENVIRONMENT_PORT))
    kwik_app = Kwik(settings=BaseKwikSettings(BACKEND_PORT=INSTANCE_PORT), api_router=api_router)

    with patch("kwik.applications.run.uvicorn.run") as uvicorn_run:
        run(kwik_app)

    assert uvicorn_run.call_args.args == (kwik_app.app,)
    assert uvicorn_run.call_args.kwargs["port"] == INSTANCE_PORT
    assert uvicorn_run.call_args.kwargs["reload"] is False


@pytest.mark.usefixtures("production_env")
def test_run_uses_the_given_settings() -> None:
    """Settings passed to run() take precedence over the environment."""
    settings = ServerSettings(BACKEND_HOST=CONFIGURED_HOST, BACKEND_PORT=ARGUMENT_PORT)

    with patch("kwik.applications.run.KwikGunicornApplication") as application:
        run(MODULE, settings=settings)

    options = application.call_args.args[1]
    assert options["bind"] == f"{CONFIGURED_HOST}:{ARGUMENT_PORT}"


def test_run_given_settings_override_the_instance_settings(monkeypatch: pytest.MonkeyPatch) -> None:
    """Settings passed to run() take precedence over the Kwik instance's settings."""
    monkeypatch.delenv("KWIK_APP_ENV", raising=False)
    kwik_app = Kwik(settings=BaseKwikSettings(BACKEND_PORT=INSTANCE_PORT), api_router=api_router)

    with patch("kwik.applications.run.uvicorn.run") as uvicorn_run:
        run(kwik_app, settings=ServerSettings(BACKEND_PORT=ARGUMENT_PORT))

    assert uvicorn_run.call_args.kwargs["port"] == ARGUMENT_PORT


@pytest.mark.usefixtures("production_env")
def test_run_in_production_with_the_key_only_in_a_secrets_dir(tmp_path: Path) -> None:
    """With the key only in a secrets directory, the subclass builds and run() starts without the key."""
    (tmp_path / "KWIK_SECRET_KEY").write_text(SECRETS_DIR_KEY)

    class SecretsDirSettings(BaseKwikSettings):
        """Redeclares model_config with a secrets directory, as applications that read Docker secrets do."""

        model_config = SettingsConfigDict(
            case_sensitive=True,
            extra="allow",
            env_prefix="KWIK_",
            env_ignore_empty=True,
            secrets_dir=tmp_path,
        )

    assert SecretsDirSettings().SECRET_KEY == SECRETS_DIR_KEY
    assert "KWIK_SECRET_KEY" not in os.environ

    with patch("kwik.applications.run.KwikGunicornApplication") as application:
        run(MODULE)

    assert application.call_args.args[0] == f"{MODULE}.app"
    application.return_value.run.assert_called_once_with()


@pytest.mark.parametrize(
    ("level", "expected"), [("DEBUG", "debug"), ("SUCCESS", "info"), ("TRACE", "debug"), ("CRITICAL", "critical")]
)
@pytest.mark.usefixtures("production_env")
def test_the_log_level_reaches_gunicorn(level: LOG_LEVELS, expected: str) -> None:
    """In production too the setting counts, with the closest level where gunicorn does not have one."""
    with patch("kwik.applications.run.KwikGunicornApplication") as application:
        run(MODULE, settings=ServerSettings(LOG_LEVEL=level))

    options = application.call_args.args[1]
    assert options["loglevel"] == expected


@pytest.mark.parametrize(("level", "expected"), [("DEBUG", "debug"), ("SUCCESS", "info"), ("TRACE", "trace")])
def test_the_log_level_reaches_uvicorn(level: LOG_LEVELS, expected: str) -> None:
    """uvicorn, which has no level for success, does not stop at it."""
    with patch("kwik.applications.run.uvicorn.run") as uvicorn_run:
        run(MODULE, settings=ServerSettings(APP_ENV="development", LOG_LEVEL=level))

    given = uvicorn_run.call_args.kwargs["log_level"]
    assert given == expected
    assert given in uvicorn.config.LOG_LEVELS


PROXIES = "10.0.0.1,10.1.0.0/16"


@pytest.mark.usefixtures("production_env")
@pytest.mark.parametrize(
    ("setting", "expected"),
    [
        ({}, None),
        ({"FORWARDED_ALLOW_IPS": PROXIES}, PROXIES),
        ({"PROXY_HEADERS": False}, ""),
        # The application counts the proxies itself, and needs the address of whoever has opened the connection.
        ({"PROXY_COUNT": 1}, ""),
        ({"PROXY_COUNT": 1, "FORWARDED_ALLOW_IPS": PROXIES}, ""),
    ],
)
def test_the_trusted_proxies_reach_gunicorn(setting: dict[str, object], expected: str | None) -> None:
    """Without the setting gunicorn goes by its own variable; an empty list trusts nobody, so no header is read."""
    with patch("kwik.applications.run.KwikGunicornApplication") as application:
        run(MODULE, settings=ServerSettings(**setting))

    options = application.call_args.args[1]
    assert options["forwarded_allow_ips"] == expected
    gunicorn = KwikGunicornApplication(MODULE, options)
    if expected is not None:
        assert gunicorn.cfg.forwarded_allow_ips == [one for one in expected.split(",") if one]


@pytest.mark.parametrize(
    ("setting", "headers", "allowed"),
    [
        ({}, True, None),
        ({"FORWARDED_ALLOW_IPS": PROXIES}, True, PROXIES),
        ({"PROXY_HEADERS": False}, False, None),
        ({"PROXY_COUNT": 2}, False, None),
    ],
)
def test_the_trusted_proxies_reach_uvicorn(setting: dict[str, object], *, headers: bool, allowed: str | None) -> None:
    """The same in development."""
    with patch("kwik.applications.run.uvicorn.run") as uvicorn_run:
        run(MODULE, settings=ServerSettings(APP_ENV="development", **setting))

    given = uvicorn_run.call_args.kwargs
    assert (given["proxy_headers"], given["forwarded_allow_ips"]) == (headers, allowed)
