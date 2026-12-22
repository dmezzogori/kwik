"""
What a type checker finds in an application that uses an installed kwik.

A checker ignores the annotations of an installed package that has no `py.typed`: every kwik call is then `Any`, and no
missed `await` is found. The checks of kwik's own sources cannot see that, so this test installs the wheel.
"""

from __future__ import annotations

import re
import shutil
import subprocess
import sys
from pathlib import Path
from typing import TYPE_CHECKING

import pytest

if TYPE_CHECKING:
    from collections.abc import Callable

ROOT = Path(__file__).resolve().parents[1]
SAMPLE = ROOT / "tests" / "data" / "missed_awaits.txt"
MISSED = "# missed"
# What mypy reports for a coroutine that is dropped, and for one that is tested as a boolean.
MISSED_AWAIT_CODES = {"unused-coroutine", "truthy-bool"}
FINDING = re.compile(r"^app\.py:(?P<line>\d+): error: .*\[(?P<code>[a-z-]+)]$", re.MULTILINE)


@pytest.fixture
def run_uv(tmp_path: Path) -> Callable[..., str]:
    """Return a function that runs a uv command in the temporary directory and returns its output."""
    uv = shutil.which("uv")
    assert uv is not None

    def run(*arguments: str | Path) -> str:
        return subprocess.run(  # noqa: S603 - uv resolved on PATH, the arguments are this test's own
            [uv, *arguments], cwd=tmp_path, capture_output=True, text=True, check=True
        ).stdout

    return run


def test_mypy_finds_missed_awaits_against_the_installed_package(tmp_path: Path, run_uv: Callable[..., str]) -> None:
    """With the wheel in an environment of its own, and kwik's settings, mypy reports each missed await and no more."""
    # The versions of this environment, so that a release of another package does not change the result.
    (tmp_path / "versions.txt").write_text(run_uv("pip", "freeze", "--exclude-editable", "--python", sys.executable))
    run_uv("build", "--wheel", "--out-dir", tmp_path / "dist", ROOT)
    (wheel,) = (tmp_path / "dist").glob("*.whl")
    run_uv("venv", "--python", sys.executable, "installed")
    python = tmp_path / "installed" / "bin" / "python"
    run_uv("pip", "install", "--python", python, "--constraint", "versions.txt", wheel, "mypy")
    sample = SAMPLE.read_text("utf-8")
    (tmp_path / "app.py").write_text(sample, "utf-8")

    result = subprocess.run(  # noqa: S603 - the interpreter of the environment made here
        [python, "-m", "mypy", "--config-file", ROOT / "pyproject.toml", "--cache-dir", "mypy-cache", "app.py"],
        cwd=tmp_path,
        capture_output=True,
        text=True,
        check=False,
    )

    findings = {int(line): code for line, code in FINDING.findall(result.stdout)}
    missed = {number for number, line in enumerate(sample.splitlines(), start=1) if line.endswith(MISSED)}
    assert missed
    assert findings.keys() == missed, result.stdout + result.stderr
    assert set(findings.values()) == MISSED_AWAIT_CODES
