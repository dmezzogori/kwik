"""The classes of a project that lack what 2.0 asks of them: the fields of a CRUD class, a method of a store."""

from __future__ import annotations

from typing import TYPE_CHECKING

import pytest

from .snippets import convert_files

if TYPE_CHECKING:
    from pathlib import Path

CRUD = """
from typing import ClassVar
from kwik.crud import AutoCRUD, crud_roles, crud_users
from kwik.crud.roles import CRUDRole
from vendor import FIELDS, Mixin
"""
STORE = """
from kwik import Kwik
from kwik.auth import AuthSessionStore, InMemoryAuthSessionStore
from vendor import VendorStore

class Rest:
    def create(self, session): ...
    def get(self, session_id): ...
    def update(self, session): ...
    def rotate(self, session_id, *, expected_token_id, new_token_id, expires_at, rotated_at): ...
    def revoke(self, session_id, *, at): ...
"""
REVOKE_USER = "    def revoke_user(self, user_id, *, at, except_session_id=None): ...\n"
MIXIN = "class Fields:\n    list_allowed_fields = {'id'}\n"
BASE = "class Base[A](AutoCRUD[A, A, A, A, A]):\n    list_allowed_fields = FIELDS\n"
APPLICATION = "app = Kwik(settings=None, auth_session_store=Store())\n"


def found(tmp_path: Path, code: str, source: str) -> list[str]:
    """Return the classes that the entries of ``code`` name, for the module ``app.m`` with ``source``."""
    converted = convert_files(tmp_path, {"src/app/m.py": source})
    entries = [entry for entry in converted.entries if entry.code == code]
    lines = source.splitlines()
    names = [entry.message.split("`")[1].removeprefix("app.m.") for entry in entries]
    assert all(f"class {name}" in lines[entry.line - 1] for name, entry in zip(names, entries, strict=True))
    return names


@pytest.mark.parametrize(
    ("classes", "expected"),
    [
        ("class Books(AutoCRUD[int, int, int, int, int]): ...", ["Books"]),
        ("class Books(AutoCRUD[int, int, int, int, int]):\n    list_allowed_fields = {'id'}", []),
        ("class Books(AutoCRUD[int, int, int, int, int]):\n    list_allowed_fields: ClassVar[set[str]] = FIELDS", []),
        # Once for the base class of several, where one line is enough
        (
            "class Base[A](AutoCRUD[A, A, A, A, A]): ...\nclass Books(Base[int]): ...\nclass Shelves(Base[int]): ...",
            ["Base"],
        ),
        (f"{BASE}class Books(Base[int]): ...", []),
        # The first class of the order that has the attribute counts, and that of `AutoCRUD` is None
        (f"{MIXIN}class Books(Fields, AutoCRUD[int, int, int, int, int]): ...", []),
        (f"{MIXIN}class Books(AutoCRUD[int, int, int, int, int], Fields): ...", ["Books"]),
        ("class Books(AutoCRUD[int, int, int, int, int]):\n    list_allowed_fields: ClassVar[set[str]]", ["Books"]),
        ("class Books(AutoCRUD[int, int, int, int, int]):\n    list_allowed_fields = None", ["Books"]),
        ("class Books(AutoCRUD[int, int, int, int, int]):\n    list_allowed_fields: ClassVar[None] = None", ["Books"]),
        (f"{BASE}class Books(Base[int]):\n    list_allowed_fields = None\nclass Novels(Books): ...", ["Books"]),
        ("class Roles(CRUDRole): ...", []),
        ("class Roles(CRUDRole):\n    list_allowed_fields = None", ["Roles"]),
        (
            "class B(AutoCRUD[int, int, int, int, int]):\n    def __init__(self): self.list_allowed_fields = FIELDS",
            [],
        ),
        # The class of kwik has a list
        ("class Users(type(crud_users)): ...", []),
        ("class Roles(type(crud_roles)):\n    list_allowed_fields = None", ["Roles"]),
        ("class Books(Mixin): ...", []),
    ],
)
def test_a_crud_class_without_the_fields_for_lists(tmp_path: Path, classes: str, expected: list[str]) -> None:
    """It is a question for the class where the fields begin to be missing, and not for those that derive from it."""
    assert found(tmp_path, "CV029", f"{CRUD}\n{classes}\n") == expected


def test_a_crud_class_of_a_test(tmp_path: Path) -> None:
    """Its lists are refused as those of the application are; the entry says when that matters."""
    source = (
        f"{CRUD}class Books(AutoCRUD[int, int, int, int, int]): ...\n"
        "def test_a(context):\n    class Shelves(AutoCRUD[int, int, int, int, int]): ...\n"
        "    Shelves().get_multi(name='a', context=context)\n"
    )
    result = convert_files(tmp_path, {"src/app/m.py": "", "tests/test_a.py": source})
    entries = [entry for entry in result.entries if entry.code == "CV029"]
    assert [source.splitlines()[entry.line - 1].split("(")[0].strip() for entry in entries] == [
        "class Books",
        "class Shelves",
    ]
    assert {(entry.path.name, entry.severity) for entry in entries} == {("test_a.py", "review")}
    says = (
        "where a client can filter or sort a list of the class, or code of the project passes filters or `sort` to "
        "`get_multi`, name the fields in `list_allowed_fields`, or"
    )
    assert all((entry.fix or "").startswith(says) for entry in entries)


@pytest.mark.parametrize(
    ("store", "expected"),
    [
        ("class Store(Rest): ...\n", ["Store"]),
        (f"class Store(Rest):\n{REVOKE_USER}", []),
        ("class Store(Rest):\n    revoke_user = VendorStore.revoke_user\n", []),
        # The method of the protocol does nothing
        ("class Store(Rest, AuthSessionStore): ...\n", ["Store"]),
        ("class Store(InMemoryAuthSessionStore): ...\n", []),
        ("class Store(Rest, VendorStore): ...\n", []),
    ],
)
def test_a_store_without_a_method_that_every_store_needs(tmp_path: Path, store: str, expected: list[str]) -> None:
    """2.0 refuses it when the application is made."""
    assert found(tmp_path, "CV028", f"{STORE}\n{store}{APPLICATION}") == expected


def test_a_class_that_is_given_to_nobody_is_no_store(tmp_path: Path) -> None:
    """Nothing says that it has to have all the methods."""
    assert found(tmp_path, "CV028", f"{STORE}\nclass Store(Rest): ...\n") == []


def test_another_kind_of_store_that_the_configuration_names(tmp_path: Path) -> None:
    """The option is for each class that holds a session; one without the other methods too keeps no auth sessions."""
    source = "class Store:\n    def get(self, key): ...\n"
    settings = '[tool.kwik-migrate]\nasync_roots = ["app.m"]\nstores = ["app.m.Store"]\n'
    converted = convert_files(tmp_path, {"src/app/m.py": source, "pyproject.toml": settings})
    assert "CV028" not in {entry.code for entry in converted.entries}
