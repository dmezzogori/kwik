"""run() reads only server settings, so it starts in production without the secret key (kwik 1.17.0)."""

from __future__ import annotations

from unittest.mock import patch

import pytest

from kwik.api.api import api_router
from kwik.applications import Kwik
from kwik.applications.run import run
from kwik.settings import BaseKwikSettings, ServerSettings

MODULE = "some.module"
CONFIGURED_HOST = "0.0.0.0"  # noqa: S104
CONFIGURED_PORT = 9123
CONFIGURED_WORKERS = 4
ENVIRONMENT_PORT = 9200
INSTANCE_PORT = 9300
ARGUMENT_PORT = 9400


@pytest.fixture
def production_env(monkeypatch: pytest.MonkeyPatch) -> pytest.MonkeyPatch:
    """Production environment with no secret key configured."""
    monkeypatch.delenv("KWIK_SECRET_KEY", raising=False)
    monkeypatch.setenv("KWIK_APP_ENV", "production")
    return monkeypatch


def test_run_module_in_production_without_secret_key(production_env: pytest.MonkeyPatch) -> None:
    """A module path runs under gunicorn with bind and workers from the environment, no key needed."""
    production_env.setenv("KWIK_BACKEND_HOST", CONFIGURED_HOST)
    production_env.setenv("KWIK_BACKEND_PORT", str(CONFIGURED_PORT))
    production_env.setenv("KWIK_BACKEND_WORKERS", str(CONFIGURED_WORKERS))

    with patch("kwik.applications.run.KwikGunicornApplication") as application:
        run(MODULE)

    app_path, options = application.call_args.args
    assert app_path == f"{MODULE}.app"
    assert options["bind"] == f"{CONFIGURED_HOST}:{CONFIGURED_PORT}"
    assert options["workers"] == CONFIGURED_WORKERS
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
