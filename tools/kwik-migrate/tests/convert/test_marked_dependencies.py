"""Tests for the functions that tests take out of a ``Depends``: ``requires_book(1).dependency(context=...)``."""

from pathlib import Path

import pytest

from .test_tests_graph import APP, TEST_FILE, Project, convert_files, of_tests

GUARDS = """
from typing import Annotated, Any
from fastapi import Depends, Security, params
from kwik.dependencies import NoUserContext
from app.crud import crud_books
def requires_book(entity_id):
    def _check(context: NoUserContext) -> None:
        crud_books.get_if_exist(entity_id=entity_id, context=context)
    return Depends(_check)
def requires_typed(entity_id) -> params.Depends:
    def _check(context: NoUserContext) -> None:
        crud_books.get_if_exist(entity_id=entity_id, context=context)
    return Security(dependency=_check, scopes=[])
def requires_name(name):
    def _check() -> str: return name
    return Depends(_check)
def through(entity_id): return requires_book(entity_id)
def either(entity_id): return requires_book(entity_id) if entity_id else requires_name("a")
def uncached(marker): return Depends(marker.dependency, use_cache=False)
def load(context: NoUserContext): return crud_books.get(entity_id=1, context=context)
LOADED = Depends(load)
class Marked:
    def __init__(self, dependency): self.dependency = dependency
"""


def with_tests(tmp_path: Path, body: str) -> Project:
    """Convert an application with functions that give a ``Depends``, and a test with some lines."""
    lines = "".join(f"    {line}\n" for line in body.splitlines())
    test = (
        "import pytest\nfrom fastapi import Depends\nfrom app import guards\n"
        "from app.guards import LOADED, requires_book\n"
        "@pytest.fixture\ndef guard(): return requires_book(1)\n"
        f"def test_a(admin_context, guard, unknown):\n{lines}"
    )
    files = {"src/app/guards.py": GUARDS.lstrip(), TEST_FILE: test}
    return of_tests(convert_files(tmp_path, APP | files))


@pytest.mark.parametrize(
    ("body", "call"),
    [
        ("requires_book(1).dependency(context=admin_context)", None),
        ("check = requires_book(1).dependency\ncheck(context=admin_context)", "check(context=admin_context)"),
        ("marker = requires_book(1)\nmarker.dependency(admin_context)", "marker.dependency(admin_context)"),
        ("guards.requires_typed(1).dependency(admin_context)", None),
        ("guards.through(1).dependency(admin_context)", None),
        ("LOADED.dependency(admin_context)", None),
        ("guard.dependency(admin_context)", None),
    ],
)
def test_a_call_of_what_a_marker_was_given(tmp_path: Path, body: str, call: str | None) -> None:
    """It is awaited as a call of the function itself, whatever gives the ``Depends``."""
    found = with_tests(tmp_path, body)
    source = found.files[TEST_FILE]
    assert f"await {call or body}\n" in source
    assert "async def test_a(" in source
    assert not [entry for entry in found.entries if "tests" in entry.path.parts]


@pytest.mark.parametrize(
    ("first", "again"),
    [
        ("LOADED", "marker = Depends(marker.dependency)"),
        ("requires_book(1)", "marker = Depends(marker.dependency, use_cache=False)"),
        ("requires_book(1)", "marker = guards.uncached(marker)"),
        ("requires_book(1)", "marker = guards.uncached(marker)\nmarker = guards.uncached(marker=marker)"),
        ("requires_book(1)", "for _ in range(2): marker = guards.uncached(guards.uncached(marker))"),
        ("requires_book(1)", "\n".join(["marker = Depends(marker.dependency)"] * 9)),
    ],
)
def test_a_marker_that_is_made_of_itself(tmp_path: Path, first: str, again: str) -> None:
    """What the variable was given at first is found, and the search for it ends."""
    found = with_tests(tmp_path, f"marker = {first}\n{again}\nmarker.dependency(admin_context)")
    assert "    await marker.dependency(admin_context)\n" in found.files[TEST_FILE]
    of_test = [entry for entry in found.entries if "tests" in entry.path.parts]
    assert all(entry.message.startswith("dependency in ") for entry in of_test)  # what ``Depends`` gets there


@pytest.mark.parametrize(
    "body",
    [
        "guards.requires_name('a').dependency()",
        "guards.Marked(print).dependency(admin_context)",
        "unknown.dependency(admin_context)",
        "assert requires_book(1).dependency",
    ],
)
def test_a_call_of_something_else(tmp_path: Path, body: str) -> None:
    """Nothing is awaited for a function that stays as it is, or for an attribute of another object."""
    found = with_tests(tmp_path, body)
    assert "await" not in found.files[TEST_FILE]
    assert not [entry for entry in found.entries if "tests" in entry.path.parts]
    assert ("    def _check() -> str" in found.files["src/app/guards.py"]) == ("requires_name" in body)


def test_a_call_of_what_one_of_two_markers_was_given(tmp_path: Path) -> None:
    """What is a coroutine only at times has an entry."""
    found = with_tests(tmp_path, "guards.either(1).dependency(admin_context)")
    assert "await" not in found.files[TEST_FILE]
    [entry] = [entry for entry in found.entries if "tests" in entry.path.parts]
    assert (entry.code, entry.severity) == ("CV022", "edit")


def test_what_a_marker_was_given_is_passed_on(tmp_path: Path) -> None:
    """A function that is given away has the entry of any other one; one that only computes stays as it is."""
    found = with_tests(tmp_path, "unknown(requires_book(1).dependency)\nunknown(guards.requires_name('a').dependency)")
    [entry] = [entry for entry in found.entries if "tests" in entry.path.parts]
    assert (entry.code, "`app.guards.requires_book.<locals>._check`" in entry.message) == ("CV011", True)
    assert "    def _check() -> str: return name\n" in found.files["src/app/guards.py"]
