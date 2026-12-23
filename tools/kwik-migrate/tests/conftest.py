"""Shared test helpers."""

import shutil
import subprocess
import sys
from pathlib import Path

import pytest

pytest_plugins = ("pytester",)


def write(path: Path, text: str) -> Path:
    """Write ``text`` to ``path``, creating parent directories."""
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(text, encoding="utf-8")
    return path


def command(*args: str, first: str = "", **options: object) -> subprocess.CompletedProcess[str]:
    """Run the command as a process of its own, once the statements ``first`` have run in it."""
    code = f"import sys\nfrom kwik_migrate.cli import main\n{first}\nsys.exit(main(sys.argv[1:]))\n"
    streams = {"stdout": subprocess.PIPE, "stderr": subprocess.PIPE} | options
    return subprocess.run([sys.executable, "-c", code, *args], check=False, text=True, **streams)  # noqa: S603


def apply_diff(diff: Path, root: Path) -> None:
    """Apply ``diff`` to the files below ``root`` with git."""
    git = shutil.which("git")
    assert git is not None
    subprocess.run([git, "apply", "--whitespace=nowarn", str(diff.resolve())], cwd=root, check=True)  # noqa: S603


FULL = Path("/dev/full")
"""A file that takes nothing."""


@pytest.fixture
def lazy_project() -> Path:
    """Return the fixture project with lazy, dynamic and eager relationships."""
    return Path(__file__).parent / "fixtures" / "lazy_project"
