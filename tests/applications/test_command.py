"""The command `kwik`: its options, and where it looks for the application that it is given."""

import subprocess
import sys
from importlib.metadata import PackageNotFoundError, version
from pathlib import Path
from typing import TYPE_CHECKING
from unittest.mock import MagicMock, patch

import pytest

from kwik import Kwik
from kwik.__main__ import main
from tests.app_models import OWN_MODELS

if TYPE_CHECKING:
    from collections.abc import Generator

APPLICATION = "main:kwik_app"
USAGE_ERROR = 2
FOUND = "main.py of the current directory"
# The import ends the server, with the status after which gunicorn does not start another worker.
MODULE_THAT_ENDS = f"import sys\nprint({FOUND!r}, file=sys.stderr, flush=True)\nsys.exit(3)\n"
SERVER_TIMEOUT = 60


@pytest.fixture
def run() -> Generator[MagicMock]:
    """Take the place of the function that starts the server."""
    with patch("kwik.__main__.run") as replaced:
        yield replaced


def give_arguments(monkeypatch: pytest.MonkeyPatch, *arguments: str) -> None:
    """Set the arguments of the command, and restore the import path that it changes after the test."""
    monkeypatch.setattr(sys, "argv", ["kwik", *arguments])
    monkeypatch.setattr(sys, "path", sys.path.copy())


@pytest.mark.skipif(OWN_MODELS, reason="kwik's own application has the plain models, which this process has not")
def test_without_arguments_kwiks_own_application_starts(monkeypatch: pytest.MonkeyPatch, run: MagicMock) -> None:
    """`kwik` serves an application with kwik's own routes."""
    give_arguments(monkeypatch)

    main()

    (application,) = run.call_args.args
    assert isinstance(application, Kwik)


def test_the_application_is_passed_on(monkeypatch: pytest.MonkeyPatch, run: MagicMock) -> None:
    """`kwik <module>:<name>` serves that application."""
    give_arguments(monkeypatch, APPLICATION)

    main()

    run.assert_called_once_with(APPLICATION)


def test_the_version_is_looked_up_only_when_asked_for(monkeypatch: pytest.MonkeyPatch, run: MagicMock) -> None:
    """A source tree that is not installed as a package has no version, and its application starts."""
    give_arguments(monkeypatch, APPLICATION)

    with patch("kwik.__main__.version", side_effect=PackageNotFoundError("kwik")):
        main()

    run.assert_called_once_with(APPLICATION)


@pytest.mark.parametrize("option", ["--help", "-h"])
def test_help_prints_the_usage_and_ends(
    option: str, monkeypatch: pytest.MonkeyPatch, run: MagicMock, capsys: pytest.CaptureFixture[str]
) -> None:
    """The usage goes to the standard output, and no server starts."""
    give_arguments(monkeypatch, option)

    with pytest.raises(SystemExit) as ended:
        main()

    assert ended.value.code == 0
    assert capsys.readouterr().out.startswith("usage: kwik ")
    run.assert_not_called()


def test_version_prints_the_version_and_ends(
    monkeypatch: pytest.MonkeyPatch, run: MagicMock, capsys: pytest.CaptureFixture[str]
) -> None:
    """The version is that of the installed package."""
    give_arguments(monkeypatch, "--version")

    with pytest.raises(SystemExit) as ended:
        main()

    assert ended.value.code == 0
    assert capsys.readouterr().out == f"kwik {version('kwik')}\n"
    run.assert_not_called()


@pytest.mark.parametrize("arguments", [["--reload"], ["--vers"], [APPLICATION, "--port=80"], [APPLICATION, "other"]])
def test_unknown_arguments_are_refused(
    arguments: list[str], monkeypatch: pytest.MonkeyPatch, run: MagicMock, capsys: pytest.CaptureFixture[str]
) -> None:
    """What the command does not know is an error that names it, and no server starts."""
    give_arguments(monkeypatch, *arguments)

    with pytest.raises(SystemExit) as ended:
        main()

    assert ended.value.code == USAGE_ERROR
    assert arguments[-1] in capsys.readouterr().err
    run.assert_not_called()


@pytest.mark.parametrize("environment", ["development", "production"])
def test_the_application_is_found_in_the_current_directory(
    environment: str, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """The installed script finds a module of the current directory, which Python itself does not look into then."""
    (tmp_path / "main.py").write_text(MODULE_THAT_ENDS)
    monkeypatch.setenv("KWIK_APP_ENV", environment)
    monkeypatch.setenv("KWIK_HOTRELOAD", "false")
    monkeypatch.setenv("KWIK_BACKEND_PORT", "0")
    script = Path(sys.executable).with_name("kwik")

    result = subprocess.run(  # noqa: S603 - the script of this environment
        [script, APPLICATION], cwd=tmp_path, capture_output=True, text=True, check=False, timeout=SERVER_TIMEOUT
    )

    assert FOUND in result.stderr
