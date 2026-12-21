"""Tests for the command line entry point."""

from pathlib import Path

from kwik_migrate.cli import default_root, main

from .conftest import write

USAGE_ERROR = 2


def test_unknown_subcommand_exits_2() -> None:
    """An unknown subcommand is a usage error, not a SystemExit."""
    assert main(["nope"]) == USAGE_ERROR


def test_default_root_is_nearest_pyproject_directory(tmp_path: Path) -> None:
    """The default root is the nearest ancestor of the first path holding a pyproject.toml."""
    write(tmp_path / "pyproject.toml", "")
    write(tmp_path / "src/app/models.py", "x = 1\n")
    assert default_root([tmp_path / "src/app/models.py"]) == tmp_path
    assert default_root([tmp_path / "src"]) == tmp_path
