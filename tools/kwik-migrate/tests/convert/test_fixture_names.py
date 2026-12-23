"""Tests for ``request.getfixturevalue(name)`` where ``name`` is not a literal, and its values are in sight or not."""

from pathlib import Path

import pytest

from .test_tests_graph import APP, CREATE, IMPORTS, MADE, Project, convert_files, of_tests

CONFTEST = f"""{IMPORTS}
@pytest.fixture
def reader(admin_context): return {CREATE}
@pytest.fixture
def writer(admin_context): return {CREATE}
@pytest.fixture
def number(): return 1
{MADE}"""
CONSTANTS = """
RIGHTS = {"reader": 1, "writer": 2}
FIXTURES = {1: "reader", 2: "writer"}
NAMES = ("reader", "writer")
PAIRS = [("reader", 1), ("writer", 2)]
FIRST = "reader"
LAST = "writer"
KNOWN = "number"
PLAIN = ["number"]
OPEN = ["number"]
OPEN.append(str())
class Kinds:
    names = [FIRST, "writer"]
    NAMES = [*NAMES]
"""
TEST = "@pytest.mark.parametrize({})\ndef test_a(request, admin_context, name, right=1):\n    {}\n"
ASKED = "assert request.getfixturevalue(name)"
MISSING = "cannot set up `reader`, `writer`: "


def entry_of(tmp_path: Path, test: str) -> tuple[str, str, str] | None:
    """Return the code, message and fix of the only entry of a test, which awaits something; None without one."""
    imports = f"from tests import kinds\nfrom tests.kinds import {', '.join(NAMES)}\nfrom app.models import Book\n"
    source = f"{IMPORTS}{imports}{test}    {CREATE}\n"
    files = {
        "tests/__init__.py": "",
        "tests/kinds.py": CONSTANTS,
        "tests/conftest.py": CONFTEST,
        "tests/test_m.py": source,
    }
    found: Project = of_tests(convert_files(tmp_path, APP | files))
    assert "async def test_a(" in found.files["tests/test_m.py"]
    entries = [(entry.code, entry.message, entry.fix or "") for entry in found.entries]
    assert len(entries) <= 1
    return entries[0] if entries else None


NAMES = ("RIGHTS", "FIXTURES", "NAMES", "PAIRS", "FIRST", "KNOWN", "PLAIN", "OPEN", "Kinds")


@pytest.mark.parametrize(
    "given",
    [
        '"name", ["reader", "writer"]',
        '"name", NAMES',
        '"name", kinds.NAMES',
        '"name", Kinds.names',
        '"name", RIGHTS',
        '"name", list(RIGHTS)',
        '"name", sorted(RIGHTS.keys())',
        '"name", FIXTURES.values()',
        '"name", [*NAMES, "number"]',
        '"name", [FIRST, pytest.param("writer", id="b")]',
        '["name"], [("reader",), ("writer",)]',
        '("name", "right"), [("reader", 1), ("writer", 2)]',
        '"right, name", [(1, "reader"), pytest.param(2, "writer")]',
        '("name", "right"), PAIRS',
        '"name, right", RIGHTS.items()',
        'argnames="name", argvalues=NAMES',
    ],
)
def test_names_that_a_mark_takes_from_a_constant(tmp_path: Path, given: str) -> None:
    """They are as good as written in the mark."""
    code, message, _ = entry_of(tmp_path, TEST.format(given, ASKED)) or ("", "", "")
    assert (code, MISSING in message) == ("CV052", True)


@pytest.mark.parametrize(
    "body",
    [
        f"for name in NAMES: {ASKED}",
        f"for name, right in PAIRS: {ASKED}",
        "assert [request.getfixturevalue(name) for name in RIGHTS]",
        f"name = FIRST; {ASKED}",
    ],
)
def test_names_that_a_test_takes_from_a_constant(tmp_path: Path, body: str) -> None:
    """A loop over them, or a variable."""
    code, message, _ = entry_of(tmp_path, f"def test_a(request, admin_context):\n    {body}\n") or ("", "", "")
    assert (code, "`reader`" in message) == ("CV052", True)


@pytest.mark.parametrize("given", ['"name", PLAIN', '"name", [KNOWN]', '("name", "right"), [("number", 1)]'])
def test_names_of_fixtures_that_stay_sync(tmp_path: Path, given: str) -> None:
    """They can be set up there, and give no function."""
    assert entry_of(tmp_path, TEST.format(given, ASKED)) is None


@pytest.mark.parametrize("used", ["'reader', 'writer'", "*NAMES", "*RIGHTS", "FIRST, kinds.LAST", "*Kinds.names"])
def test_names_that_a_mark_has_set_up(tmp_path: Path, used: str) -> None:
    """The mark that sets them up may take them from the same constant."""
    marks = f"@pytest.mark.usefixtures({used})\n"
    assert entry_of(tmp_path, marks + TEST.format('"name", NAMES', ASKED)) is None


@pytest.mark.parametrize(
    "given",
    ['"name", OPEN', '"name", [str()]', '"name", made()', '"name", Kinds.NAMES', '"name", PAIRS[0]', '"name", [NAMES]'],
)
def test_names_that_are_not_in_sight(tmp_path: Path, given: str) -> None:
    """The entry says both that may be wrong: an async fixture, and one that gives a coroutine function."""
    code, message, fix = entry_of(tmp_path, f"made = list\n{TEST.format(given, ASKED)}") or ("", "", "")
    assert code == "CV011"
    assert "cannot set up an async one where an event loop runs" in message
    assert "request it by a parameter" in fix


@pytest.mark.parametrize("given", ['"name", ["make_book"]', '"name", ["number", "make_book"]'])
def test_names_of_a_fixture_that_gives_a_function(tmp_path: Path, given: str) -> None:
    """They are in sight and can be set up: only what calls the function is not known."""
    code, message, fix = entry_of(tmp_path, TEST.format(given, ASKED)) or ("", "", "")
    assert code == "CV011"
    assert "gives a coroutine function, and nothing in sight shows what calls that" in message
    assert fix == "`await` what a call of the value returns"


def test_names_of_an_async_fixture_and_of_one_that_gives_a_function(tmp_path: Path) -> None:
    """Both are known, so each has its entry in the first run."""
    test = f"{IMPORTS}{TEST.format('"name", ["reader", "make_book"]', ASKED)}    {CREATE}\n"
    found = convert_files(tmp_path, APP | {"tests/conftest.py": CONFTEST, "tests/test_m.py": test})
    at_call = [entry for entry in found.entries if entry.path.name == "test_m.py"]
    assert sorted(entry.code for entry in at_call) == ["CV011", "CV052"]
    assert ["set up `reader`: " in entry.message for entry in at_call if entry.code == "CV052"] == [True]


def test_what_follows_from_a_name_that_cannot_be_set_up(tmp_path: Path) -> None:
    """Whoever meets the error in another test looks everywhere but at this one."""
    _, message, _ = entry_of(tmp_path, TEST.format('"name", NAMES', ASKED)) or ("", "", "")
    assert message.endswith(
        "pytest keeps the error of a session fixture: every later test that uses it fails in its setup with "
        "`Runner.run() cannot be called from a running event loop`"
    )


@pytest.mark.parametrize(("params", "code"), [("NAMES", "CV052"), ("PLAIN", None), ("OPEN", "CV011")])
def test_the_params_of_a_fixture(tmp_path: Path, params: str, code: str | None) -> None:
    """A fixture that gets others by its own parameter names them in its decorator."""
    fixture = (
        f"@pytest.fixture(params={params})\ndef user(request, admin_context):\n    {CREATE}\n"
        "    return request.getfixturevalue(request.param)\n"
    )
    found = entry_of(tmp_path, f"{fixture}def test_a(user, admin_context):\n")
    assert (found and found[0]) == code


GIVES = {
    "a constant": "def test_a(request):\n    asked = request.getfixturevalue(MAKER)\n",
    "a local variable": "def test_a(request):\n    name = 'make_book'\n    asked = request.getfixturevalue(name)\n",
    "a mark": (
        "@pytest.mark.parametrize('name', ['make_book'])\ndef test_a(request, name):\n"
        "    asked = request.getfixturevalue(name)\n"
    ),
    "a loop": (
        "def test_a(request):\n    for name in ['make_book', MAKER]:\n"
        "        asked = request.getfixturevalue(name)\n    "
    ),
}


@pytest.mark.parametrize("way", GIVES)
def test_a_name_in_sight_is_read_as_a_literal_one(tmp_path: Path, way: str) -> None:
    """What the fixture gives is awaited where code in sight calls it, and only its setup is left to do."""
    source = f"{IMPORTS}MAKER = 'make_book'\n{GIVES[way]}    assert asked().id\n"
    found = of_tests(convert_files(tmp_path, APP | {"tests/conftest.py": CONFTEST, "tests/test_m.py": source}))
    assert "    assert (await asked()).id\n" in found.files["tests/test_m.py"]
    assert [entry.code for entry in found.entries] == ["CV052"]


def test_the_client_by_a_name_in_sight(tmp_path: Path) -> None:
    """Its requests are awaited."""
    source = f"{IMPORTS}CLIENT = 'client'\ndef test_a(request):\n    request.getfixturevalue(CLIENT).get('/')\n"
    found = of_tests(convert_files(tmp_path, APP | {"tests/test_m.py": source}))
    assert "    await request.getfixturevalue(CLIENT).get('/')\n" in found.files["tests/test_m.py"]
    assert [entry.code for entry in found.entries] == ["CV052"]


@pytest.mark.parametrize(
    ("inner", "code"),
    [
        ("def ask(name):\n        return request.getfixturevalue(name)()\n    assert ask(made())", "CV011"),
        ("ask = lambda name: request.getfixturevalue(name)()\n    assert ask(made())", "CV011"),
        ("def ask():\n        return request.getfixturevalue(name)()\n    assert ask()", "CV052"),
    ],
)
def test_a_name_that_an_inner_function_has_too(tmp_path: Path, inner: str, code: str) -> None:
    """The values of the mark are those of its own parameter only."""
    test = f"@pytest.mark.parametrize('name', ['make_book'])\ndef test_a(request, name):\n    {inner}\n"
    source = f"from app.elsewhere import made\n{IMPORTS}{test}"
    found = of_tests(convert_files(tmp_path, APP | {"tests/conftest.py": CONFTEST, "tests/test_m.py": source}))
    assert [entry.code for entry in found.entries] == [code]
    assert ("await request" in found.files["tests/test_m.py"]) == (code == "CV052")
