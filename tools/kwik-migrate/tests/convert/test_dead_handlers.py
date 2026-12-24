"""Tests for the ``except IntegrityError`` of 1.x that a taken email no longer reaches."""

from pathlib import Path

import pytest
from kwik_migrate.report import Entry

from .snippets import convert_files

IMPORTS = (
    "import asyncio\nimport sqlalchemy.exc\nfrom kwik.crud import crud_roles, crud_users\n"
    "from kwik.crud.users import _CRUDUsers\n"
    "from kwik.dependencies import UserContext\nfrom kwik.exceptions import DuplicatedEntityError, KwikError\n"
    "from sqlalchemy.exc import IntegrityError, OperationalError\nfrom vendor import other, users\n"
    "ERRORS = (IntegrityError, OperationalError)\n"
)
TRY = "async def route(context: UserContext, user_in):\n    try:\n        {}\n    except {}:\n        return 'taken'\n"
CREATE = "return crud_users.create(obj_in=user_in, context=context)"
OWN = (
    "class Users({}):\n    {}\nmine = Users()\n"
    "def route(context: UserContext, user_in):\n    try:\n        {}\n    except IntegrityError:\n        return 1\n"
)


SHARED = "from sqlalchemy.exc import IntegrityError\nSHARED = (IntegrityError, ValueError)\n"
NAMED = (
    "from app import errors\nfrom app.errors import SHARED\n"
    "EITHER = (ValueError,)\nif other:\n    EITHER = SHARED\n"
    "LONGER = (ValueError,)\nLONGER += ERRORS\n"
    "CORRECTED = ERRORS\nCORRECTED += (DuplicatedEntityError,)\n"
    "ROUND = (ValueError,)\nROUND = ROUND + (KeyError,)\n"
    "class Kept:\n    errors = ERRORS\n"
)
"""Tuples of errors in variables, one of them from another module."""


def entries_of(tmp_path: Path, source: str) -> list[Entry]:
    """Convert a module ``app.m`` twice, and return the entries of the first run about such a handler."""
    files = {"pyproject.toml": "", "src/app/errors.py": SHARED, "src/app/m.py": IMPORTS + source}
    result = convert_files(tmp_path, files)
    return [entry for entry in result.entries if entry.code == "CV046"]


@pytest.mark.parametrize(
    ("body", "method"),
    [
        (CREATE, "create"),
        ("user = crud_users.update(entity_id=1, obj_in=user_in, context=context)", "update"),
        ("crud_users.create_if_not_exist(obj_in=user_in, context=context, filters={})", "create_if_not_exist"),
        (f"with context.session.begin_nested():\n            {CREATE}", "create"),
        (f"if user_in.email:\n            {CREATE}", "create"),
        ("await asyncio.to_thread(crud_users.create, obj_in=user_in, context=context)", "create"),
        ("return [crud_users.create(obj_in=one, context=context) for one in user_in]", "create"),
        (f"try:\n            {CREATE}\n        except OperationalError:\n            pass", "create"),
        (f"crud_roles.get(entity_id=1, context=context)\n        {CREATE}", "create"),
    ],
)
def test_what_raises_another_error_for_a_taken_email(tmp_path: Path, body: str, method: str) -> None:
    """Wherever it is in the ``try``, the handler has one entry that names it, and is a question."""
    source = TRY.format(body, "IntegrityError")
    [entry] = entries_of(tmp_path, source)
    assert (entry.severity, entry.line) == (
        "review",
        1 + (IMPORTS + source).splitlines().index("    except IntegrityError:"),
    )
    assert entry.message == (
        f"`app.m.route` catches `IntegrityError` around `crud_users.{method}`, which raises `DuplicatedEntityError` "
        "for a taken email in 2.0: the handler does not get that"
    )
    fix = entry.fix or ""
    assert "catch `DuplicatedEntityError`, of `kwik.exceptions`, too, and before any handler of `KwikError`" in fix
    assert "keep the one that is there if something else in the `try` writes" in fix


@pytest.mark.parametrize(
    ("caught", "is_reported"),
    [
        ("IntegrityError as error", True),
        ("sqlalchemy.exc.IntegrityError", True),
        ("(IntegrityError, ValueError)", True),
        ("IntegrityError:\n        return 1\n    except KwikError", True),
        ("(KwikError, IntegrityError)", False),
        ("(Exception, IntegrityError)", False),
        ("(BaseException, IntegrityError)", False),
        ("ERRORS", True),
        ("(DuplicatedEntityError, IntegrityError)", False),
        # Through names, also of another module, and with ``*`` and ``+``
        ("SHARED", True),
        ("errors.SHARED", True),
        ("(*ERRORS, ValueError)", True),
        ("(*SHARED, KwikError)", False),
        ("ERRORS + (ValueError,)", True),
        ("(ValueError,) + errors.SHARED", True),
        ("ERRORS + (KwikError,)", False),
        ("EITHER", True),
        ("LONGER", True),
        ("CORRECTED", False),
        ("ROUND", False),
        ("Kept.errors", True),
        ("other()", False),
        ("IntegrityError:\n        return 1\n    except DuplicatedEntityError", False),
        ("OperationalError", False),
        ("Exception", False),
    ],
)
def test_what_the_handler_catches(tmp_path: Path, caught: str, is_reported: bool) -> None:  # noqa: FBT001
    """It is alone or in a tuple; where another one has the new error, somebody has corrected it."""
    assert len(entries_of(tmp_path, NAMED + TRY.format(CREATE, caught))) == is_reported


def test_a_variable_of_the_function(tmp_path: Path) -> None:
    """It is followed as one of the module is, and has what the function gives it."""
    source = TRY.format(CREATE, "caught").replace("    try:", "    {}\n    try:")
    assert len(entries_of(tmp_path / "old", source.format("caught = (*ERRORS, ValueError)"))) == 1
    assert entries_of(tmp_path / "both", source.format("caught = (IntegrityError, KwikError)")) == []


@pytest.mark.parametrize("base", ["_CRUDUsers", "type(crud_users)"])
@pytest.mark.parametrize(
    ("members", "body", "is_reported"),
    [
        ("pass", "mine.create(obj_in=user_in, context=context)", True),
        ("pass", "mine.get(entity_id=1, context=context)", False),
        ("def create(self, *, obj_in, context): ...", "mine.create(obj_in=user_in, context=context)", True),
        ("def invite(self, user_in): ...", "mine.invite(user_in)", False),
        ("pass", "crud_roles.create(obj_in=user_in, context=context)", False),
        ("pass", "users.create(obj_in=user_in, context=context)", False),
        ("pass", "def later():\n            return mine.create(obj_in=user_in, context=context)", False),
    ],
)
def test_whose_method_it_is(
    tmp_path: Path,
    base: str,
    members: str,
    body: str,
    is_reported: bool,  # noqa: FBT001
) -> None:
    """It is one of ``crud_users``, or of a class that derives from its class."""
    assert len(entries_of(tmp_path, OWN.format(base, members, body))) == is_reported


@pytest.mark.parametrize(
    ("called", "raises"),
    [
        (["update"], "`mine.update`, which raises"),
        (["create"], "`mine.create`, which may raise"),
        (["update", "create"], "`mine.update` and `mine.create`, which may raise"),
    ],
)
def test_a_method_that_the_project_replaces(tmp_path: Path, called: list[str], raises: str) -> None:
    """It may write the row itself, and then raises what it did before."""
    body = "\n        ".join(f"mine.{method}(obj_in=user_in, context=context)" for method in called)
    write = "def create(self, *, obj_in, context):\n        context.session.add(obj_in)"
    [entry] = entries_of(tmp_path, OWN.format("_CRUDUsers", write, body))
    assert f"around {raises} `DuplicatedEntityError` for a taken email" in entry.message


def test_a_method_of_such_a_class(tmp_path: Path) -> None:
    """There ``super()`` leads to the method of kwik."""
    source = (
        "class Users(_CRUDUsers):\n    def create(self, *, obj_in, context):\n        try:\n"
        "            return super().create(obj_in=obj_in, context=context)\n        except IntegrityError:\n"
        "            raise ValueError\n"
    )
    [entry] = entries_of(tmp_path, source)
    assert "`app.m.Users.create` catches `IntegrityError` around `super().create`" in entry.message


def test_code_outside_the_body(tmp_path: Path) -> None:
    """What a handler or ``else`` calls is not in the ``try``, and each ``try`` around a call has its own handler."""
    outside = f"{TRY.format('other()', 'IntegrityError')}    else:\n        {CREATE}\n"
    assert entries_of(tmp_path / "outside", outside.replace("return 'taken'", CREATE)) == []
    inner = f"try:\n            {CREATE}\n        except {{}}:\n            raise"
    found = entries_of(tmp_path / "both", TRY.format(inner.format("IntegrityError"), "IntegrityError"))
    assert [entry.line - IMPORTS.count("\n") for entry in found] == [5, 7]
    assert entries_of(tmp_path / "caught", TRY.format(inner.format("DuplicatedEntityError"), "IntegrityError")) == []


def test_several_calls(tmp_path: Path) -> None:
    """One entry for the handler names each of them once."""
    body = f"crud_users.update(entity_id=1, obj_in=user_in, context=context)\n        {CREATE[7:]}\n        {CREATE}"
    [entry] = entries_of(tmp_path, TRY.format(body, "IntegrityError"))
    assert "around `crud_users.update` and `crud_users.create`, which raise `DuplicatedEntityError`" in entry.message
