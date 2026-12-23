"""Tests for what an expression may stand for, through the attributes of objects."""

from pathlib import Path

import pytest

from .snippets import convert_files

TEST = """
from collections.abc import Callable
from dataclasses import dataclass
from typing import NamedTuple
import pytest
from kwik.crud import crud_users
from pydantic import BaseModel
@pytest.fixture
def load(admin_context):
    def _load(number): return crud_users.get(entity_id=number, context=admin_context)
    return _load
def plain(number): return number
{}
    send: Callable
    def use(self, make): self.send = make
    def run(self): return self.send(1)
def test_given(): assert Page(send=plain).run() == 1
def test_set(load):
    page = Page(send=plain)
    page.use(load)
    page.run()
"""


@pytest.mark.parametrize(
    ("header", "is_known"),
    [
        ("@dataclass\nclass Page:", False),
        ("class Base(BaseModel): ...\nclass Page(Base):", False),
        ("class Page(NamedTuple):", False),
        # Nothing but the method gives the attribute a value.
        ("class Page:", True),
    ],
)
def test_an_attribute_that_a_class_declares(tmp_path: Path, header: str, is_known: bool) -> None:  # noqa: FBT001
    """The constructor of some classes gets it: then what a method sets is not all that it may be."""
    files = {"tests/conftest.py": 'pytest_plugins = ("kwik.testing.fixtures",)\n'}
    out = convert_files(tmp_path, files | {"tests/test_a.py": TEST.format(header)}).files["tests/test_a.py"]
    assert ("async def run(self): return await self.send(1)" in out) == is_known


OF_BASE = """
class Base:
{}    def run(self): return self.send(1)
class TestIn(Base):
    @pytest.fixture(autouse=True)
    def setup(self, load): self.send = load
    def test_in(self): assert self.run() == 1
class TestOther(Base):
    @pytest.fixture(autouse=True)
    def setup(self, load, other): self.send = {}
"""


@pytest.mark.parametrize("declared", ["", "    send: Callable\n", "    send = None\n", "    send: Callable = None\n"])
@pytest.mark.parametrize(("given", "is_known"), [("load", True), ("other", False)])
def test_an_attribute_that_a_subclass_sets(tmp_path: Path, declared: str, given: str, is_known: bool) -> None:  # noqa: FBT001
    """A class that gives it no value, or None, has what any class that derives from it does."""
    files = {"tests/conftest.py": 'pytest_plugins = ("kwik.testing.fixtures",)\n'}
    source = TEST.partition("{}")[0] + OF_BASE.format(declared, given)
    out = convert_files(tmp_path, files | {"tests/test_a.py": source}).files["tests/test_a.py"]
    assert ("async def run(self): return await self.send(1)" in out) == is_known
