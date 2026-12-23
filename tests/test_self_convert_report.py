"""Tests for `scripts/self_convert_report.py` and for the arguments of `scripts/kwik_self_convert.sh`, which runs it."""

from __future__ import annotations

import json
import os
import subprocess
import sys
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parents[1]
REPORT_SCRIPT = ROOT / "scripts" / "self_convert_report.py"
CONVERT_SCRIPT = ROOT / "scripts" / "kwik_self_convert.sh"
DONE = 0
NOT_RUN = 1
WRONG_USE = 2
CONFTEST = """
@pytest.fixture
def client():
    return make_client()

def make_client():
    return object()

@pytest.fixture
def shelf():
    return []
"""
BOOKS = """
@pytest.fixture
def shelf():
    return ()

def fill():
    return Book()

class TestBooks:
    def test_helper(self):
        fill()

    def test_fixture(self, client):
        pass

    def test_overridden(self, shelf):
        pass

    def test_alone(self):
        pass

    def test_lost(self, gone):
        pass

    def test_passes(self):
        pass
"""
BROKEN = "from app import gone\n\ndef test_one(): pass\n\ndef test_two(): pass\n"
# Each entry with a text on its line, for the line to be looked up.
ENTRIES = (
    ("conftest.py", "return object()", "CV061", "edit"),
    ("conftest.py", "return []", "CV082", "review"),
    ("test_books.py", "return Book()", "CV023", "edit"),
    ("test_broken.py", "import gone", "CV080", "edit"),
)
MISSING_FIXTURE = "E       fixture 'gone' not found"
CASES = (
    ("test_helper", '<failure message="TypeError: no context"/>'),
    ("test_fixture[a]", '<failure message="assert 1 == 2"/>'),
    ("test_overridden", '<error message="failed on setup with &quot;app.errors.NotReady: wait&quot;"/>'),
    ("test_alone", '<failure message="TypeError: nobody said it&#10;TypeError: b"/>'),
    ("test_lost", f'<error message="failed on setup with &quot;file /x.py, line 9&#10;{MISSING_FIXTURE}&#10;"/>'),
    ("test_passes", ""),
)
EXPECTED = """\
4 entries: 3 edit, 1 review
     1 CV023 edit
     1 CV061 edit
     1 CV080 edit
     1 CV082 review
1 passed, 5 failed, 1 files not imported
     2 TypeError
     1 AssertionError
     1 NotReady
     1 fixture not found
  not imported: test_broken.py, 2 test functions, 1 entries
2 failures with an entry on the code that the test leads to, which may be about something else
3 failures without one:
  test_books.py::TestBooks::test_overridden: app.errors.NotReady: wait"
  test_books.py::TestBooks::test_alone: TypeError: nobody said it
  test_books.py::TestBooks::test_lost: fixture 'gone' not found
"""
# What a test fails with when its database has not started.
NO_DATABASE = (
    "docker.errors.DockerException: Error while fetching server API version",
    "testcontainers.core.exceptions.ContainerStartException: no",
    "TimeoutError: Command execution did not succeed within 60.000 seconds.",
)


def run(*command: str, **variables: str) -> subprocess.CompletedProcess[str]:
    """Run `command` from the repository root, with `variables` in its environment."""
    return subprocess.run(  # noqa: S603 - the scripts are this checkout's own
        command, cwd=ROOT, env={**os.environ, **variables}, capture_output=True, text=True, check=False
    )


def write_run(root: Path) -> list[str]:
    """Write the tests, the report and the junit files of a run, and return the arguments that name them."""
    tests, junit, report = root / "tests", root / "junit", root / "report.json"
    tests.mkdir()
    junit.mkdir()
    sources = {"conftest.py": CONFTEST, "test_books.py": BOOKS, "test_broken.py": BROKEN}
    for name, source in sources.items():
        (tests / name).write_text(source, "utf-8")
    entries = [
        {
            "path": f"tests/{name}",
            "line": next(number for number, line in enumerate(sources[name].splitlines(), 1) if text in line),
            "code": code,
            "severity": severity,
        }
        for name, text, code, severity in ENTRIES
    ]
    report.write_text(json.dumps({"entries": entries}), "utf-8")
    owner = "tests-converted.test_books.TestBooks"
    cases = "".join(f'<testcase classname="{owner}" name="{name}">{body}</testcase>' for name, body in CASES)
    (junit / "books.xml").write_text(f"<testsuites><testsuite>{cases}</testsuite></testsuites>", "utf-8")
    (junit / "broken.xml").write_text(
        '<testsuites><testsuite><testcase classname="" name="tests-converted.test_broken">'
        '<error message="collection failure"/></testcase></testsuite></testsuites>',
        "utf-8",
    )
    return [str(report), "--junit", str(junit), "--tests", str(tests)]


def test_the_results_and_what_has_no_entry(tmp_path: Path) -> None:
    """A failure has an entry when its test leads there by a helper or a fixture, the nearest one of that name."""
    result = run(sys.executable, str(REPORT_SCRIPT), *write_run(tmp_path))

    assert result.stderr == ""
    assert result.stdout == EXPECTED
    assert result.returncode == DONE


def test_no_results(tmp_path: Path) -> None:
    """A run without a junit file is an error, not a suite without failures."""
    arguments = write_run(tmp_path)
    for file in (tmp_path / "junit").iterdir():
        file.unlink()

    result = run(sys.executable, str(REPORT_SCRIPT), *arguments)

    assert result.returncode == NOT_RUN
    assert "no test ran" in result.stderr


@pytest.mark.parametrize("error", NO_DATABASE)
def test_a_database_that_did_not_start(tmp_path: Path, error: str) -> None:
    """A test without its database says nothing about the conversion, so there are no results then."""
    arguments = write_run(tmp_path)
    failure = f'<error message="failed on setup with &quot;{error}&quot;"/>'
    case = f'<testcase classname="tests-converted.test_books" name="test_one">{failure}</testcase>'
    (tmp_path / "junit" / "more.xml").write_text(f"<testsuites>{case}</testsuites>", "utf-8")

    result = run(sys.executable, str(REPORT_SCRIPT), *arguments)

    assert result.returncode == NOT_RUN
    assert error in result.stderr
    assert "passed" not in result.stdout


def test_the_conversion_keeps_what_a_directory_holds(tmp_path: Path) -> None:
    """`--keep` takes only an empty directory, and leaves one with files as it is."""
    file = tmp_path / "notes.txt"
    file.write_text("mine", "utf-8")

    result = run(str(CONVERT_SCRIPT), "--keep", str(tmp_path))

    assert result.returncode == WRONG_USE
    assert "is not empty" in result.stderr
    assert [path.read_text("utf-8") for path in tmp_path.iterdir()] == ["mine"]


def test_the_conversion_needs_docker(tmp_path: Path) -> None:
    """Without Docker the script stops at once, and leaves nothing behind."""
    result = run(str(CONVERT_SCRIPT), DOCKER_HOST="tcp://127.0.0.1:1", TMPDIR=str(tmp_path))

    assert result.returncode == NOT_RUN
    assert "Docker does not answer" in result.stderr
    assert result.stdout == ""
    assert list(tmp_path.iterdir()) == []


def test_the_conversion_keeps_nothing_in_the_tree_it_copies(tmp_path: Path) -> None:
    """`--keep` takes no directory inside the 2.0 tree, which would be copied into itself."""
    result = run(str(CONVERT_SCRIPT), "--keep", str(tmp_path / "kept"), KWIK_2_0=str(tmp_path))

    assert result.returncode == WRONG_USE
    assert "is inside" in result.stderr
    assert list((tmp_path / "kept").iterdir()) == []
