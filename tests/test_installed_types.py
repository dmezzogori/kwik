"""
What a type checker finds in an application that uses an installed kwik.

A checker ignores the annotations of an installed package that has no `py.typed`: every kwik call is then `Any`, and no
missed `await` is found. The checks of kwik's own sources cannot see that, so these tests install the wheel.
"""

import re
import shutil
import subprocess
import sys
from pathlib import Path
from typing import TYPE_CHECKING, NamedTuple

import pytest

if TYPE_CHECKING:
    from collections.abc import Callable

ROOT = Path(__file__).resolve().parents[1]
MISSED_AWAITS = ROOT / "tests" / "data" / "missed_awaits.txt"
OWN_MODELS = ROOT / "tests" / "data" / "own_models.txt"
# What mypy reports for a coroutine that is dropped, and for one that is tested as a boolean.
MISSED_AWAIT_CODES = {"unused-coroutine", "truthy-bool"}
FINDING = re.compile(r"^app\.py:(?P<line>\d+): error: .*\[(?P<code>[a-z-]+)]$", re.MULTILINE)


class Checked(NamedTuple):
    """What mypy says about a sample."""

    findings: dict[int, str]
    output: str


@pytest.fixture(scope="module")
def check(tmp_path_factory: pytest.TempPathFactory) -> Callable[[str], Checked]:
    """Return a function that checks a module of an application, with the wheel in an environment of its own."""
    directory = tmp_path_factory.mktemp("installed_types")
    uv = shutil.which("uv")
    assert uv is not None

    def run_uv(*arguments: str | Path) -> str:
        return subprocess.run(  # noqa: S603 - uv resolved on PATH, the arguments are this test's own
            [uv, *arguments], cwd=directory, capture_output=True, text=True, check=True
        ).stdout

    # The versions of this environment, so that a release of another package does not change the result.
    (directory / "versions.txt").write_text(run_uv("pip", "freeze", "--exclude-editable", "--python", sys.executable))
    run_uv("build", "--wheel", "--out-dir", directory / "dist", ROOT)
    (wheel,) = (directory / "dist").glob("*.whl")
    run_uv("venv", "--python", sys.executable, "installed")
    python = directory / "installed" / "bin" / "python"
    run_uv("pip", "install", "--python", python, "--constraint", "versions.txt", wheel, "mypy")

    def run(sample: str) -> Checked:
        (directory / "app.py").write_text(sample, "utf-8")
        result = subprocess.run(  # noqa: S603 - the interpreter of the environment made here
            [python, "-m", "mypy", "--config-file", ROOT / "pyproject.toml", "--cache-dir", "mypy-cache", "app.py"],
            cwd=directory,
            capture_output=True,
            text=True,
            check=False,
        )
        findings = {int(line): code for line, code in FINDING.findall(result.stdout)}
        return Checked(findings, result.stdout + result.stderr)

    return run


def lines_that_end_in(marker: str, sample: str) -> set[int]:
    """Return the numbers of the lines of a sample that a checker has to report."""
    marked = {number for number, line in enumerate(sample.splitlines(), start=1) if line.endswith(marker)}
    assert marked
    return marked


def test_mypy_finds_missed_awaits_against_the_installed_package(check: Callable[[str], Checked]) -> None:
    """With the wheel, and kwik's settings, mypy reports each missed await and no more."""
    sample = MISSED_AWAITS.read_text("utf-8")

    checked = check(sample)

    assert checked.findings.keys() == lines_that_end_in("# missed", sample), checked.output
    assert set(checked.findings.values()) == MISSED_AWAIT_CODES


def test_mypy_knows_the_classes_of_the_application(check: Callable[[str], Checked]) -> None:
    """What kwik returns has the types of the application's own classes, and a use that does not fit is refused."""
    sample = OWN_MODELS.read_text("utf-8")

    checked = check(sample)

    assert checked.findings.keys() == lines_that_end_in("# refused", sample), checked.output
