"""Tests for the command line entry point."""

import subprocess
import sys
from pathlib import Path

import pytest
from kwik_migrate.cli import default_root, main

from .conftest import write

USAGE_ERROR = 2
INTERRUPTED = 130


def test_unknown_subcommand_exits_2() -> None:
    """An unknown subcommand is a usage error, not a SystemExit."""
    assert main(["nope"]) == USAGE_ERROR


def test_an_interrupt_while_the_command_is_loaded_leaves_no_traceback() -> None:
    """LibCST takes a moment to import; the program that is installed ends as it does later."""
    code = (
        "import sys\nfrom importlib.metadata import entry_points\n"
        "class Interrupted:\n"
        "    def find_spec(self, name, *_):\n"
        "        if name == 'libcst':\n            raise KeyboardInterrupt\n"
        "[script] = entry_points(group='console_scripts', name='kwik-migrate')\n"
        "sys.meta_path[:0] = [Interrupted()] * (sys.argv.pop() == 'yes')\n"
        "sys.exit(script.load()())\n"
    )
    for is_interrupted, status, message in (
        ("yes", INTERRUPTED, "kwik-migrate: interrupted; no file was changed\n"),
        ("no", USAGE_ERROR, "invalid choice: 'nope'"),
    ):
        args = [sys.executable, "-c", code, "nope", is_interrupted]
        done = subprocess.run(args, check=False, capture_output=True, text=True)  # noqa: S603
        assert done.returncode == status
        assert message in done.stderr
        assert "Traceback" not in done.stderr


def test_default_root_is_nearest_pyproject_directory(tmp_path: Path) -> None:
    """The default root is the nearest ancestor of the first path holding a pyproject.toml."""
    write(tmp_path / "pyproject.toml", "")
    write(tmp_path / "src/app/models.py", "x = 1\n")
    assert default_root([tmp_path / "src/app/models.py"]) == tmp_path
    assert default_root([tmp_path / "src"]) == tmp_path


def test_a_link_is_told_and_a_path_is_not(tmp_path: Path, capsys: pytest.CaptureFixture[str]) -> None:
    """What is behind a link to a directory is not read, and a file outside the root that is given is no surprise."""
    write(tmp_path / "shared/m.py", "def read(session):\n    return session.query(Book).all()\n")
    write(tmp_path / "project/src/app/m.py", "")
    (tmp_path / "project/src/app/shared").symlink_to(tmp_path / "shared")
    root = ("--root", str(tmp_path / "project"))
    assert main(["prepare", "lazy-loads", str(tmp_path / "project/src"), *root]) == 0
    told = "kwik-migrate: Python files that were left out: any in src/app/shared, which is a link\n"
    assert capsys.readouterr().err == told
    diff = ("--diff-out", str(tmp_path / "query.diff"))
    assert main(["prepare", "query", str(tmp_path / "shared"), *root, *diff]) == 0
    assert "select(Book)" in (tmp_path / "shared/m.py").read_text()
    assert capsys.readouterr().err == ""
