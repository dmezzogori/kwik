"""Tests for `scripts/self_convert_report.py` and for the arguments of `scripts/kwik_self_convert.sh`, which runs it."""

from __future__ import annotations

import json
import subprocess
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
REPORT_SCRIPT = ROOT / "scripts" / "self_convert_report.py"
CONVERT_SCRIPT = ROOT / "scripts" / "kwik_self_convert.sh"
DONE = 0
NO_TEST_RAN = 1
WRONG_USE = 2
CONFTEST = """
import pytest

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
import pytest
from app import (
    old_name,
    Book,
)

@pytest.fixture
def shelf(shelf):
    return shelf

class TestBooks:
    def fill(self):
        return Book()

    def test_helper(self):
        self.fill()

    def test_fixture(self, client):
        pass

    def test_overridden(self, shelf):
        pass

    @pytest.mark.usefixtures("client")
    def test_by_mark(self):
        pass

    def test_import(self):
        old_name()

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
    ("test_books.py", "    old_name,", "CV080", "edit"),
    ("test_broken.py", "import gone", "CV080", "edit"),
)
MISSING_FIXTURE = "E       fixture 'gone' not found"
CASES = (
    ("test_helper", '<failure message="TypeError: no context"/>'),
    ("test_fixture[a]", '<failure message="assert 1 == 2"/>'),
    ("test_overridden", '<error message="failed on setup with &quot;app.errors.NotReady: wait&quot;"/>'),
    ("test_by_mark", '<failure message="TypeError: a&#10;TypeError: b"/>'),
    ("test_import", '<failure message="NameError: old_name"/>'),
    ("test_alone", '<failure message="TypeError: nobody said it"/>'),
    ("test_lost", f'<error message="failed on setup with &quot;file /x.py, line 9&#10;{MISSING_FIXTURE}&#10;"/>'),
    ("test_passes", ""),
)
EXPECTED = """\
5 entries: 4 edit, 1 review
     1 CV023 edit
     1 CV061 edit
     2 CV080 edit
     1 CV082 review
1 passed, 7 failed, 1 files not imported
     3 TypeError
     1 AssertionError
     1 NotReady
     1 NameError
     1 fixture not found
  not imported: test_broken.py, 2 test functions, 1 entries
5 failures with an entry, 2 without
  test_books.py::TestBooks::test_alone: TypeError: nobody said it
  test_books.py::TestBooks::test_lost: fixture 'gone' not found
"""


def run(*command: str) -> subprocess.CompletedProcess[str]:
    """Run `command` from the repository root."""
    return subprocess.run(  # noqa: S603 - the scripts are this checkout's own
        command, cwd=ROOT, capture_output=True, text=True, check=False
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
    """A failure has an entry when its test leads there, by a helper, a fixture, a mark or an import."""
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

    assert result.returncode == NO_TEST_RAN
    assert "no test ran" in result.stderr


def test_the_conversion_keeps_what_a_directory_holds(tmp_path: Path) -> None:
    """`--keep` takes only an empty directory, and leaves one with files as it is."""
    file = tmp_path / "notes.txt"
    file.write_text("mine", "utf-8")

    result = run(str(CONVERT_SCRIPT), "--keep", str(tmp_path))

    assert result.returncode == WRONG_USE
    assert "is not empty" in result.stderr
    assert [path.read_text("utf-8") for path in tmp_path.iterdir()] == ["mine"]
