"""
Small projects of tests, each converted and then run by pytest with what stands for kwik and SQLAlchemy of 2.0.

A coroutine that nothing awaits is an error there, so a test that passes still checks what it did before. The random
projects of ``test_tests_graph_random`` have the same shapes together.
"""

import re
from collections.abc import Iterable
from dataclasses import dataclass
from pathlib import Path

import pytest
from kwik_migrate.convert import findings, given_to_sync
from kwik_migrate.convert.analysis import Analysis
from kwik_migrate.convert.findings import OWN_FIXTURE
from kwik_migrate.convert.report_state import OTHER_OBJECT
from kwik_migrate.convert.tests_graph import CHECK_CONVERTED, MAKE_SESSION, REQUEST_SCHEMA, USED_BY_KWIK
from kwik_migrate.report import Entry

from .conftest import analyse_, check_invariants, write_files
from .follow import follow
from .snippets import Project, convert_files
from .test_tests_graph import of_tests
from .test_tests_graph_random import APP, CREATE, libraries, node_id, run

IMPORTS = (
    "import pytest\nfrom unittest.mock import MagicMock\nfrom app.crud import crud_books\nfrom app.models import Book\n"
    "from kwik.crud import Context\nfrom kwik.database import create_engine, create_session\n"
    "from kwik.models import Base\nfrom kwik.testing.fixtures import rolled_back_session\n"
)
PLUGIN = "pytest_plugins = ('kwik.testing.fixtures',)\n"
STORED = (
    "@pytest.fixture\ndef stored(session):\n    book = Book()\n    session.add(book)\n    session.flush()\n"
    "    return book\n"
)
"""A fixture that several tests share."""
USES_STORED = "def test_stored(stored):\n    assert stored.id > 0\n"


@dataclass(frozen=True)
class Run:
    """A project after its conversion, the analysis that it was made from, and which of its tests pass then."""

    analysis: Analysis
    project: Project
    passed: dict[str, bool]
    said: str

    @property
    def entries(self) -> list[tuple[str, str]]:
        """Return each entry by its code and the function that its message names first."""
        return [(entry.code, entry.message.split("`")[1]) for entry in self.project.entries]

    def text(self, name: str) -> str:
        """Return a module without the usual imports."""
        return self.project.files[name].partition("import rolled_back_session\n")[2].removeprefix(PLUGIN)


def converted_run(tmp_path: Path, conftest: str, **others: str) -> Run:
    """Convert a project whose tests all pass with 1.x, and run them with 2.0; ``others`` are more modules of tests."""
    modules = {f"tests/{name}.py": IMPORTS + text for name, text in others.items()}
    return converted_files(tmp_path, APP | {"tests/conftest.py": IMPORTS + PLUGIN + conftest} | modules)


def converted_files(tmp_path: Path, files: dict[str, str]) -> Run:
    """Convert a project, and run its tests, which all pass with 1.x, with 2.0."""
    root = tmp_path / "project"
    write_files(root, files)
    before, said = run(root, libraries(tmp_path / "one", is_async=False))
    assert before, said
    assert all(before.values()), said
    analysis = analyse_(root)
    check_invariants(analysis)
    project = of_tests(convert_files(root, files))
    library = libraries(tmp_path / "two", is_async=True)
    # What a test leaves behind that is reported is found when another one runs, so they run apart.
    ids = [node_id(test) for test in sorted(analysis.sync_tests.keys() & before.keys())]
    passed, said = run(root, library, *(f"--deselect={one}" for one in ids))
    if ids:
        others, more = run(root, library, *ids)
        passed, said = passed | others, said + more
    assert passed.keys() == before.keys(), said
    return Run(analysis, project, passed, said)


# -- overrides below the root conftest -------------------------------------------------------------------------

FAKE = "@pytest.fixture\ndef session():\n    return MagicMock()\n"
OWN = "@pytest.fixture\ndef session(engine):\n    with rolled_back_session(engine) as s:\n        yield s\n"
SAME = "@pytest.fixture\ndef session(session):\n    session.add(Book())\n    return session\n"


def in_class(source: str) -> str:
    """Return a fixture as a method."""
    return "".join(f"    {line}\n" for line in source.replace("session(", "session(self, ").splitlines())


@pytest.mark.parametrize(
    ("others", "reported"),
    [
        # Each of these gives the shared fixture an async session, as kwik's own is for the other tests.
        ({"deep/conftest": OWN, "deep/test_d": USES_STORED}, ["tests.deep.conftest.session"]),
        ({"deep/conftest": SAME, "deep/test_d": USES_STORED}, ["tests.deep.conftest.session"]),
        ({"test_d": OWN + USES_STORED}, ["tests.test_d.session"]),
        (
            {"test_d": f"class TestD:\n{in_class(SAME)}    def test_d(self, stored):\n        assert stored.id > 0\n"},
            ["tests.test_d.TestD.session"],
        ),
        # Nothing that these tests do leads to the shared fixture.
        ({"test_d": f"{FAKE}def test_d(session):\n    assert session.scalar(1)\n"}, []),
        ({"deep/conftest": FAKE, "deep/test_d": "def test_d(session):\n    assert session.scalar(1)\n"}, []),
        ({"test_d": f"{FAKE}def test_d(request):\n    assert request.getfixturevalue('session')\n"}, []),
        (
            {
                "deep/conftest": FAKE.replace("fixture", "fixture(autouse=True)"),
                "deep/test_d": "def test_d():\n    assert 1\n",
            },
            [],
        ),
    ],
)
def test_a_fixture_that_tests_with_another_session_share(
    tmp_path: Path, others: dict[str, str], reported: list[str]
) -> None:
    """What some tests put in the place of kwik's session does not keep the fixture of the others as it is."""
    found = converted_run(tmp_path, STORED, test_a=USES_STORED, **others)
    assert "async def stored(session):" in found.text("tests/conftest.py")
    assert found.passed == dict.fromkeys(found.passed, True), found.said
    assert found.entries == [("CV081", name) for name in reported]


ON_ENGINE = "@pytest.fixture\ndef stored(engine):\n    {}\n    return engine\n"
FAKE_ENGINE = "@pytest.fixture\ndef engine():\n    return MagicMock(is_async=False)\n"


def test_a_fixture_that_a_mark_in_a_variable_names(tmp_path: Path) -> None:
    """It gets the fake of the test as well, and is left with its finding."""
    test = "db = pytest.mark.usefixtures('stored')\n@db\ndef test_d():\n    assert 1\n"
    found = converted_run(tmp_path, STORED, test_a="def test_a(stored):\n    assert stored\n", test_d=FAKE + test)
    assert found.text("tests/conftest.py") == STORED
    assert found.passed == {"tests.test_a.test_a": False, "tests.test_d.test_d": True}
    assert [(item.holder, item.code, item.target) for item in found.analysis.blocked] == [
        ("tests.conftest.stored", "CV022", "flush")
    ]


@pytest.mark.parametrize(
    ("shared", "fake", "code", "target"),
    [
        (STORED, FAKE, "CV022", "flush"),
        (ON_ENGINE.format("Base.metadata.create_all(engine)"), FAKE_ENGINE, "CV030", "create_all"),
        (ON_ENGINE.format("with engine.connect():\n        pass"), FAKE_ENGINE, "CV022", "connect"),
    ],
)
def test_a_fixture_that_gets_a_fake(tmp_path: Path, shared: str, fake: str, code: str, target: str) -> None:
    """What some tests give it cannot be awaited, so it is left with one finding."""
    test = "def test_a(stored):\n    assert stored\n"
    found = converted_run(tmp_path, shared, test_a=test, test_d=fake + test)
    assert found.text("tests/conftest.py") == shared
    assert found.passed == {"tests.test_a.test_a": False, "tests.test_d.test_a": True}
    assert [(item.holder, item.code, item.target) for item in found.analysis.blocked] == [
        ("tests.conftest.stored", code, target)
    ]


def test_a_plugin_before_that_of_kwik(tmp_path: Path) -> None:
    """Its fixtures do not take the place of kwik's, so what uses the session gets kwik's."""
    files = APP | {
        "tests/conftest.py": f"{IMPORTS}pytest_plugins = ('tests.fakes', 'kwik.testing.fixtures')\n{STORED}",
        "tests/fakes.py": IMPORTS + FAKE,
        "tests/test_a.py": f"{USES_STORED}def test_flush(session):\n    session.flush()\n",
    }
    found = converted_files(tmp_path, files)
    assert "async def test_flush(session):\n    await session.flush()\n" in found.project.files["tests/test_a.py"]
    assert found.passed == dict.fromkeys(found.passed, True), found.said
    assert found.entries == []


MADE = (
    "@pytest.fixture\ndef make(admin_context):\n    def _make():\n"
    "        return crud_books.create(obj_in=Book(), context=admin_context)\n    return _make\n"
)
"""A fixture that gives a function which creates a book."""


@pytest.mark.parametrize("sources", ["src/", ""])
def test_the_conftest_at_the_root_of_the_project(tmp_path: Path, sources: str) -> None:
    """It has fixtures for all tests, and the plugins, which pytest wants there."""
    files = {name.replace("src/", sources): text for name, text in APP.items()} | {
        f"{sources}app/__init__.py": "",
        "conftest.py": IMPORTS + PLUGIN + STORED + MADE,
        "tests/conftest.py": IMPORTS + OWN,
        "tests/test_a.py": f"{USES_STORED}def test_make(make):\n    assert make().id > 0\n",
    }
    found = converted_files(tmp_path, files)
    assert "async def stored(session):" in found.text("conftest.py")
    assert "    async def _make():\n        return await crud_books.create(" in found.text("conftest.py")
    assert "    assert (await make()).id > 0\n" in found.project.files["tests/test_a.py"]
    assert found.passed == dict.fromkeys(found.passed, True), found.said
    assert found.entries == [("CV081", "tests.conftest.session")]


# -- functions that leave what is followed ---------------------------------------------------------------------

KEEPERS = (
    "from dataclasses import dataclass\nfrom types import SimpleNamespace\nfrom typing import Any, NamedTuple\n"
    "class Holder:\n    make = None\nSTATE = {}\n@dataclass\nclass Tools:\n    make: Any\n"
    "class Pair(NamedTuple):\n    make: Any\n"
    "class Options:\n    def __init__(self, **options):\n        self.options = options\n"
    "def first(*makes):\n    return makes[0]()\ndef named(**makes):\n    return makes['make']()\n"
    "def second(_, make):\n    return make()\n"
    "import app.crud\nfrom app.crud import BooksCRUD\nfrom unittest.mock import Mock\n"
    "def add(crud: BooksCRUD):\n    return crud.create()\n"
)
OUT_OF_SIGHT = {
    "attribute": "Holder.make = make\n    assert Holder.make().id > 0",
    "item": "STATE['make'] = make\n    assert STATE['make']().id > 0",
    "annotated_item": "STATE['made']: object = make\n    assert STATE['made']().id > 0",
    "annotated_attribute": "Holder.made: object = make\n    assert Holder.made().id > 0",
    "setattr": "setattr(Holder, 'make', make)\n    assert Holder.make().id > 0",
    "dict": "assert dict(make=make)['make']().id > 0",
    "dataclass": "assert Tools(make=make).make().id > 0",
    "named_tuple": "assert Pair(make).make().id > 0",
    "options": "assert Options(make=make).options['make']().id > 0",
    "arguments": "assert first(make).id > 0",
    "keywords": "assert named(make=make).id > 0",
    "bound": "from functools import partial\n    assert partial(first, make)().id > 0",
    "after_a_star": "assert second(*[1], make).id > 0",
    "mock": "crud = Mock(create=make)\n    assert add(crud).id > 0\n    assert crud.create().id > 0",
    "patched": (
        "patch = pytest.MonkeyPatch()\n    patch.setattr(app.crud, 'crud_books', Mock(create=make))\n"
        "    assert (lambda: app.crud.crud_books.create())().id > 0"
    ),
    "maker_of_makers": "made = SimpleNamespace(maker=maker)\n    assert made.maker(2)().id > 0",
}
"""What a test may do with a function that it gets from a fixture, where nothing follows it."""
MAKER = (
    "@pytest.fixture\ndef maker(admin_context):\n    def _maker(count):\n        def _made():\n"
    "            return crud_books.create(obj_in=Book(), context=admin_context)\n        return _made\n"
    "    return _maker\n"
)
"""A fixture that gives a function which gives one."""
ON_CLASS = (
    "@pytest.fixture\ndef on_class(request, make):\n    request.cls.made = staticmethod(make)\n"
    "@pytest.fixture\ndef on_object(request, make):\n    request.instance.make = make\n"
    "class TestIn:\n    @pytest.mark.usefixtures('on_class')\n    def test_class(self):\n"
    "        assert self.made().id > 0\n"
    "    @pytest.mark.usefixtures('on_object')\n    def test_object(self):\n        assert self.make().id > 0\n"
)
BY_NAME = (
    "@pytest.mark.parametrize('name', ['make', 'other'])\ndef test_by_name(request, name):\n"
    "    made = SimpleNamespace(make=request.getfixturevalue(name))\n    assert made.make().id > 0\n"
)


def holders(found: Run, code: str) -> list[str]:
    """Return the functions whose code the entries of a kind are about."""
    names = [re.findall(r"in `([^`]+)`|^`([^`]+)`", entry.message)[-1] for entry in found.project.entries]
    return sorted(max(name) for entry, name in zip(found.project.entries, names, strict=True) if entry.code == code)


def test_a_function_that_leaves_what_is_followed(tmp_path: Path) -> None:
    """There is one entry where it goes: what calls it from there has to await it."""
    tests = "".join(f"def test_{name}(make, maker):\n    {body}\n" for name, body in OUT_OF_SIGHT.items())
    other = MADE.replace("def make(", "def other(")
    found = converted_run(tmp_path, MADE + MAKER + other, test_a=KEEPERS + tests + ON_CLASS + BY_NAME)
    assert found.passed == dict.fromkeys(found.passed, False), found.said
    expected = [*(f"test_{name}" for name in OUT_OF_SIGHT), "test_by_name", "on_class", "on_object"]
    # A lambda calls the mock: it has the entry, and nothing is left to do once it awaits.
    expected.remove("test_patched")
    assert holders(found, "CV011") == sorted(f"tests.test_a.{name}" for name in expected)
    assert holders(found, "CV030") == ["tests.test_a.test_patched"]
    assert len(found.entries) == len(expected) + 1


def test_a_function_whose_calls_are_awaited(tmp_path: Path) -> None:
    """It has no entry, also when it is given to a mock, or comes out of another function."""
    given = MADE.replace("def make(", "def any_book(").replace("_make():", "_make(**_):")
    test = (
        "import app.crud\nfrom types import SimpleNamespace\nfrom unittest.mock import Mock\n"
        "from app.crud import BooksCRUD\nfrom app import racks, shelves\nfrom unittest.mock import patch\n"
        "def add(crud: BooksCRUD):\n    return crud.create(obj_in=1, context=2)\n"
        "class Shelf:\n    def __init__(self, crud):\n        self.crud: BooksCRUD = crud\n"
        "    def add(self):\n        return self.crud.create(obj_in=1, context=2)\n"
        "def test_mock(any_book):\n    assert add(Mock(create=any_book)).id > 0\n"
        "def test_held(any_book):\n    crud = SimpleNamespace(create=any_book)\n    assert Shelf(crud).add().id > 0\n"
        "def test_patched(any_book, admin_context, monkeypatch):\n"
        "    monkeypatch.setattr(app.crud, 'crud_books', Mock(create=any_book))\n    shelves.add(admin_context)\n"
        "def test_patched_by_name(any_book, admin_context, monkeypatch):\n    crud = Mock(create=any_book)\n"
        "    monkeypatch.setattr('app.crud.crud_books', crud)\n    shelves.add(admin_context)\n"
        "def test_patched_where_it_is_used(any_book, admin_context, monkeypatch):\n"
        "    monkeypatch.setattr('app.racks.crud_books', Mock(create=any_book))\n    racks.add(admin_context)\n"
        "def test_patched_in_a_module(any_book, admin_context, monkeypatch):\n"
        "    monkeypatch.setattr(racks, 'crud_books', Mock(create=any_book))\n    racks.add(admin_context)\n"
        "def test_patch(any_book, admin_context):\n"
        "    with patch('app.racks.crud_books', Mock(create=any_book)):\n        racks.add(admin_context)\n"
        "    with patch('app.crud.crud_books', new=Mock(create=any_book)):\n        shelves.add(admin_context)\n"
        "def test_patch_object(any_book, admin_context):\n    crud = Mock(create=any_book)\n"
        "    with patch.object(racks, 'crud_books', crud):\n        racks.add(admin_context)\n"
        "def test_patched_with_kwiks(user_factory, admin_context, monkeypatch):\n"
        "    monkeypatch.setattr(racks, 'crud_books', Mock(create=user_factory))\n    racks.add(admin_context)\n"
        "def test_maker(maker):\n    assert maker(2)().id > 0\n"
        "def test_kept(maker):\n    made = maker(2)\n    assert made().id > 0\n"
        "@pytest.mark.parametrize('name', ['stored'])\ndef test_by_name(request, name):\n"
        "    def get():\n        return request.getfixturevalue(name)\n    assert get().id > 0\n"
    )
    files = {
        "tests/conftest.py": IMPORTS + PLUGIN + STORED + MAKER + given,
        "tests/test_a.py": IMPORTS + test,
        "src/app/shelves.py": (
            "from app import crud\ndef add(context):\n    return crud.crud_books.create(obj_in=1, context=context)\n"
        ),
        "src/app/racks.py": (
            "from app.crud import crud_books\ndef add(context):\n"
            "    return crud_books.create(obj_in=1, context=context)\n"
        ),
    }
    found = converted_files(tmp_path, APP | files)
    assert found.passed == dict.fromkeys(found.passed, True), found.said
    assert found.entries == []


# -- finalizers ------------------------------------------------------------------------------------------------

FINALIZERS = {
    "function": "def fin():\n        session.add(Book())\n        session.flush()\n    request.addfinalizer(fin)",
    "decorator": "@request.addfinalizer\n    def fin():\n        session.flush()",
    "crud": (
        "def fin():\n        crud_books.create(obj_in=Book(), context=admin_context)\n    request.addfinalizer(fin)"
    ),
    "method": "request.addfinalizer(session.flush)",
    "bound": "request.addfinalizer(functools.partial(crud_books.create, obj_in=Book(), context=admin_context))",
    "lambda": "request.addfinalizer(lambda: session.flush())",
    "made": "request.addfinalizer(make)",
}


def test_what_a_finalizer_does(tmp_path: Path) -> None:
    """Pytest does not await it, so it is one finding for each, and the clean-up has to move."""
    fixtures = "".join(
        f"@pytest.fixture\ndef with_{name}(request, session, admin_context, make):\n    {body}\n    return 1\n"
        for name, body in FINALIZERS.items()
    )
    test = "".join(f"def test_{name}(with_{name}):\n    assert with_{name}\n" for name in FINALIZERS)
    found = converted_run(tmp_path, MADE + "import functools\n" + fixtures, test_a=test)
    assert found.text("tests/conftest.py").endswith(fixtures)
    assert found.passed == dict.fromkeys(found.passed, False), found.said
    said = [(entry.code, entry.message.split("`")[1].split(".")[2], entry.fix) for entry in found.project.entries]
    assert said == [("CV030", f"with_{name}", findings.AFTER_YIELD) for name in FINALIZERS]
    fixes = {item.holder.split(".")[2]: (item.code, item.fix) for item in found.analysis.blocked}
    assert fixes == dict.fromkeys((f"with_{name}" for name in FINALIZERS), ("CV030", findings.AFTER_YIELD))


# -- tests that stay sync --------------------------------------------------------------------------------------

ADDED = "def added(context):\n    return crud_books.create(obj_in=Book(), context=context)\n"
IN_UNITTEST = (
    "import unittest\nfrom app.kept import total\nfrom tests.helpers import added\n"
    "class Books(unittest.TestCase):\n    @pytest.fixture(autouse=True)\n"
    "    def setup(self, make, admin_context, session):\n"
    "        self.make = make\n        self.context = admin_context\n        self.session = session\n"
    "    def _one(self):\n        return self.make()\n    def _two(self):\n        return 1, self._one()\n"
    "    def test_fixture(self):\n        assert self.make().id > 0\n"
    "    def test_helper(self):\n        assert added(self.context).id > 0\n"
    "    def test_private(self):\n        assert self._two()[1].id > 0\n"
    "    def test_session(self):\n        self.session.flush()\n"
    "    def test_kept(self):\n        assert total(self.session)\n"
    "    def test_both(self):\n        self.make()\n        assert total(self.session)\n"
    "    def test_nothing(self):\n        assert callable(self.make)\n"
)


def test_a_test_of_unittest_next_to_others(tmp_path: Path) -> None:
    """The code that they share is converted for the others, and the methods of ``unittest`` are reported."""
    others = "from tests.helpers import added\n" + "".join(
        f"def test_{name}({needs}):\n    assert {value}.id > 0\n"
        for name, needs, value in (
            ("a", "make", "make()"),
            ("b", "make", "make()"),
            ("c", "admin_context", "added(admin_context)"),
        )
    )
    found = converted_run(tmp_path, MADE, helpers=ADDED, test_a=others, test_u=IN_UNITTEST)
    assert "    async def _make():" in found.text("tests/conftest.py")
    assert found.text("tests/helpers.py") == ADDED.replace("def", "async def").replace("return", "return await")
    assert found.text("tests/test_u.py") == IN_UNITTEST
    passing = {"tests.test_a.test_a", "tests.test_a.test_b", "tests.test_a.test_c", "tests.test_u.Books.test_nothing"}
    assert found.passed == {test: test in passing for test in found.passed}, found.said
    used = {
        entry.message.split("`")[1].rpartition(".")[2]: entry.message.split("`")[3] for entry in found.project.entries
    }
    assert used == {
        "test_fixture": "tests.conftest.make.<locals>._make",
        "test_helper": "tests.helpers.added",
        "_one": "tests.conftest.make.<locals>._make",
        "test_session": "AsyncSession.flush",
        "test_kept": "app.kept.total",
        "test_both": "app.kept.total",
    }
    fixes = {entry.message.split("`")[1].rpartition(".")[2]: entry.fix for entry in found.project.entries}
    # No ``await`` helps in a method of ``unittest``, also where only ``setup`` shares the session with others.
    assert fixes["test_kept"] == fixes["test_both"] == findings.FIX_UNITTEST
    assert {entry.code for entry in found.project.entries} == {"CV054"}


KEPT = (
    "from sqlalchemy import Engine\nfrom sqlalchemy.orm import Session\n"
    "def total(session: Session):\n    return session.scalar(1)\n"
    "def connected(engine: Engine):\n    with engine.connect():\n        return True\n"
    "def of_context(context):\n    return context.session.scalar(1)\ndef untyped(db):\n    return db.scalar(1)\n"
    "class Service:\n    def __init__(self, session: Session):\n        self.session = session\n"
    "    def run(self):\n        return total(self.session)\n"
    "def total_on(session: Session, engine: Engine):\n    assert connected(engine)\n    return total(session)\n"
    "def first(rows):\n    return rows[0].scalar(1)\ndef every(world):\n    for s in world.values():\n"
    "        assert s.scalar(1)\n    return True\n"
)
FROM_KEPT = (
    "from types import SimpleNamespace\nfrom app.kept import Service, connected, of_context, total, total_on, untyped\n"
)
FAKES = (
    f"{FROM_KEPT}class Fake:\n    def scalar(self, _):\n        return 1\n    def flush(self): ...\n"
    "@pytest.fixture\ndef session():\n    return Fake()\n"
    "def test_fake():\n    assert total(Fake()) == 1\n"
    "def test_mock():\n    assert total(MagicMock(**{'scalar.return_value': 1})) == 1\n"
    "def test_namespace():\n    assert of_context(SimpleNamespace(session=Fake())) == 1\n"
    "def test_service():\n    assert Service(Fake()).run() == 1\n"
    "def test_fixture(session):\n    session.flush()\n    assert total(session) == 1\n"
    "import unittest\nfrom sqlalchemy.orm import Session\nclass Fakes(unittest.TestCase):\n    session: Session\n"
    "    @pytest.fixture(autouse=True)\n    def setup(self, session):\n        self.session = session\n"
    "    def test_method(self):\n        self.session.flush()\n        assert total(self.session) == 1\n"
    "async def test_other():\n    assert untyped(Fake()) == 1\n"
)


def with_kept(**modules: str) -> dict[str, str]:
    """Return a project with more code that stays sync, and these modules of tests."""
    tests = {f"tests/{name}.py": IMPORTS + text for name, text in modules.items()}
    return APP | {"src/app/kept.py": KEPT} | tests


def test_fakes_for_code_that_stays_sync(tmp_path: Path) -> None:
    """These tests pass as they are, so none of them is changed or reported, nor is a fake in the place of kwik's."""
    uses = "def test_a(make, session):\n    assert make().id > 0\n    session.flush()\n"
    found = converted_files(tmp_path, with_kept(conftest=PLUGIN + MADE, test_a=uses, test_fakes=FAKES))
    assert found.text("tests/test_fakes.py") == FAKES
    assert found.passed == dict.fromkeys(found.passed, True), found.said
    assert found.entries == []


def converted_again(root: Path, names: Iterable[str]) -> list[Entry]:
    """
    Convert a project with the files ``names`` as it is now, and return the entries.

    What ``awaited`` of ``follow`` gets is not seen to be awaited.
    """
    files = {name: (root / name).read_text(encoding="utf-8") for name in names}
    entries = of_tests(convert_files(root, files)).entries
    return [one for one in entries if "awaited(" not in one.path.read_text(encoding="utf-8").splitlines()[one.line - 1]]


def passes_when_followed(found: Run, tmp_path: Path, sources: dict[str, str]) -> None:
    """
    Assert that all tests pass once what the entries say is done, and that nothing is left to do.

    A session that only the client of kwik refuses is made as before, so its entry is there again.
    """
    root = tmp_path / "project"
    assert follow(found.project.entries, sources) == found.analysis.sync_tests.keys()
    left = [entry.path for entry in found.project.entries if MAKE_SESSION in (entry.fix or "")]
    again = converted_again(root, sources)
    assert [entry.path for entry in again if MAKE_SESSION in (entry.fix or "")] == left
    assert [entry for entry in again if MAKE_SESSION not in (entry.fix or "")] == []
    passed, said = run(root, tmp_path / "two")
    assert passed == dict.fromkeys(found.passed, True), said


SEEDED = (
    "@pytest.fixture\ndef seeded(session):\n    session.add(Book())\n    session.flush()\n    return session\n"
    "@pytest.fixture\ndef more(seeded):\n    seeded.add(Book())\n    seeded.flush()\n"
)
OPENED = (
    "@pytest.fixture\ndef db(engine):\n    with rolled_back_session(engine) as s:\n        yield s\n"
    "@pytest.fixture\ndef in_db(db):\n    db.add(Book())\n    db.flush()\n"
)
"""A session of the project, which another fixture writes through."""
USES_SEEDED = "def test_seeded(seeded):\n    seeded.flush()\n"
SHOP = (
    "class Shop:\n    def __init__(self, session):\n        self.session: Session = session\n"
    "    def add(self):\n        self.session.add(Book())\n        self.session.flush()\n        return 1\n"
    "    def count(self):\n        return self.session.scalar(1)\n"
)
FROM_SHOP = "from sqlalchemy.orm import Session\nfrom app.shop import Shop\n"
GIVES_SHOP = f"{FROM_SHOP}@pytest.fixture\ndef shop(session):\n    return Shop(session)\n"


def with_shop(**modules: str) -> dict[str, str]:
    """Return a project with a class that has a method which stays sync next to one that becomes async."""
    return with_kept(**modules) | {
        "pyproject.toml": '[tool.kwik-migrate]\nkeep_sync = ["app.kept", "app.shop.Shop.count"]\n',
        "src/app/shop.py": f"from sqlalchemy.orm import Session\nfrom app.models import Book\n{SHOP}",
    }


@pytest.mark.parametrize(
    ("test", "through", "fix"),
    [
        # Nothing else has the session, so that of the sync code may be on a connection of its own.
        (
            "def test_kept(seeded):\n    assert total(seeded) == 2\n",
            "the fixture `seeded`",
            "give this test a fixture of its own on `sync_session` in the place of `seeded`",
        ),
        (
            "def test_kept(shop):\n    assert shop.count() == 1\n",
            "the fixture `shop`",
            "give this test a fixture of its own on `sync_session` in the place of `shop`",
        ),
        (
            "def test_kept(session):\n    session.add(Book())\n    session.flush()\n    assert total(session) == 2\n",
            "the fixture `session`",
            "use `sync_session` in the place of `session`",
        ),
        (
            "def test_kept(engine):\n    assert connected(engine)\n",
            "the fixture `engine`",
            "use `sync_engine` in the place of `engine`",
        ),
        (
            "def test_kept(engine):\n    assert total(create_session(engine)) == 1\n",
            "the fixture `engine`",
            "use `sync_engine` in the place of `engine`",
        ),
        (
            (
                "def test_kept(session, engine):\n    session.add(Book())\n    session.flush()\n"
                "    assert connected(engine)\n"
            ),
            "the fixture `engine`",
            "use `sync_session` in the place of `session`, and use `sync_engine` in the place of `engine`",
        ),
        # What is on the engine is committed, and so there for every connection.
        (
            "def test_kept(make, engine):\n    assert make().id > 0\n    assert connected(engine)\n",
            "the fixture `engine`",
            "use `sync_engine` in the place of `engine`, and make the test async and await the coroutines in it",
        ),
        # The sync code has to see what others write through the session of the test.
        (
            "def test_kept(make, seeded):\n    assert make().id > 0\n    assert total(seeded) == 3\n",
            "the fixture `seeded`",
            findings.THROUGH_ASYNC,
        ),
        (
            "def test_kept(user_factory, session):\n    assert user_factory().id > 0\n    assert total(session) == 2\n",
            "the fixture `session`",
            findings.THROUGH_ASYNC,
        ),
        (
            f"def test_kept(admin_context, session):\n    assert {CREATE}.id > 0\n    assert total(session) == 2\n",
            "the fixture `session`",
            findings.THROUGH_ASYNC,
        ),
        (
            (
                f"{ADDED}def test_kept(admin_context, session):\n    assert added(admin_context).id > 0\n"
                "    assert total(session) == 2\ndef test_4(admin_context):\n    assert added(admin_context).id > 0\n"
            ),
            "the fixture `session`",
            findings.THROUGH_ASYNC,
        ),
        (
            (
                f"def test_kept(session):\n    {CREATE.replace('admin_context', 'Context(session)')}\n"
                "    assert total(session) == 2\n"
            ),
            "the fixture `session`",
            findings.THROUGH_ASYNC,
        ),
        (
            "def test_kept(session, seeded):\n    assert seeded\n    assert total(session) == 2\n",
            "the fixture `session`",
            findings.THROUGH_ASYNC,
        ),
        (
            "@pytest.mark.usefixtures('seeded')\ndef test_kept(session):\n    assert total(session) == 2\n",
            "the fixture `session`",
            findings.THROUGH_ASYNC,
        ),
        # Another fixture writes through the session of this one.
        (
            "def test_kept(seeded, more):\n    assert more is None\n    assert total(seeded) == 3\n",
            "the fixture `seeded`",
            findings.THROUGH_ASYNC,
        ),
        (
            f"def test_kept(admin_context):\n    assert {CREATE}.id > 0\n    assert of_context(admin_context) == 2\n",
            "the fixture `admin_context`",
            findings.THROUGH_ASYNC,
        ),
        # The engine of the sync code is one of its own, whoever shares the session.
        (
            (
                "def test_kept(engine, session, seeded):\n    assert seeded.scalar(1) == 2\n    session.flush()\n"
                "    assert total(create_session(engine)) == 1\n"
            ),
            "the fixture `engine`",
            "use `sync_engine` in the place of `engine`, and make the test async and await the coroutines in it",
        ),
        (
            "def test_kept(session, engine, seeded):\n    assert seeded\n    assert total_on(session, engine) == 2\n",
            "the fixtures `session` and `engine`",
            f"use `sync_engine` in the place of `engine`, and {findings.THROUGH_ASYNC}",
        ),
    ],
)
def test_a_fixture_that_a_test_of_sync_code_shares(tmp_path: Path, test: str, through: str, fix: str) -> None:
    """It is converted for the others, and the test that cannot get its session has the one finding."""
    others = (
        "def test_1(seeded):\n    seeded.flush()\ndef test_2(seeded):\n    assert seeded.scalar(1) == 2\n"
        "def test_3(shop):\n    assert shop.add()\n"
    )
    files = with_shop(conftest=PLUGIN + SEEDED + MADE + GIVES_SHOP, test_a=FROM_KEPT + FROM_SHOP + test + others)
    found = converted_files(tmp_path, files)
    assert "async def seeded(session):" in found.text("tests/conftest.py")
    kept = re.search(r"def test_kept(?:.+\n)(?: .+\n)+", test)
    assert kept is not None
    assert kept[0] in found.text("tests/test_a.py")
    assert found.passed == {name: name != "tests.test_a.test_kept" for name in found.passed}, found.said
    [entry] = found.project.entries
    assert (entry.code, entry.message.split("`")[1], entry.fix) == ("CV054", "tests.test_a.test_kept", fix)
    assert entry.message.endswith(f"and is given an async session through {through}")
    passes_when_followed(found, tmp_path, files)


@pytest.mark.parametrize(
    ("test", "by_hand"),
    [
        (
            "def test_kept(shop):\n    assert shop.add()\n    assert shop.count() == 2\n",
            (
                "async def test_kept(session, shop):\n    assert await shop.add()\n"
                "    assert await session.run_sync(lambda s: Shop(s).count()) == 2\n"
            ),
        ),
        (
            (
                "def test_kept(session, shop):\n    session.add(Book())\n    session.flush()\n"
                "    assert shop.count() == 2\n"
            ),
            (
                "async def test_kept(session):\n    session.add(Book())\n    await session.flush()\n"
                "    assert await session.run_sync(lambda s: Shop(s).count()) == 2\n"
            ),
        ),
        (
            "def test_kept(shop, seeded):\n    assert shop.count() == total(seeded) == 2\n",
            (
                "async def test_kept(session, seeded):\n"
                "    count = await session.run_sync(lambda s: Shop(s).count())\n"
                "    assert count == await session.run_sync(total) == 2\n"
            ),
        ),
        (
            "def test_kept(db, in_db):\n    assert in_db is None\n    assert total(db) == 2\n",
            ("async def test_kept(db, in_db):\n    assert in_db is None\n    assert await db.run_sync(total) == 2\n"),
        ),
        (
            "def test_kept(session):\n    added(session)\n    assert total(session) == 2\n",
            (
                "async def test_kept(session):\n    await added(session)\n"
                "    assert await session.run_sync(total) == 2\n"
            ),
        ),
    ],
)
def test_an_object_for_sync_code_on_the_session_of_others(tmp_path: Path, test: str, by_hand: str) -> None:
    """A sync session of its own would not see their rows: the sync code runs through theirs, and makes the object."""
    helper = "def added(session: Session):\n    session.add(Book())\n    session.flush()\n"
    others = f"{helper}def test_1(session):\n    added(session)\ndef test_2(shop):\n    assert shop.add()\n"
    files = with_shop(
        conftest=PLUGIN + SEEDED + OPENED + GIVES_SHOP,
        test_a=FROM_KEPT + FROM_SHOP + test + others,
        test_b=USES_SEEDED,
    )
    found = converted_files(tmp_path, files)
    assert test in found.text("tests/test_a.py")
    assert found.passed == {name: name != "tests.test_a.test_kept" for name in found.passed}, found.said
    opened, entry = found.project.entries
    assert (opened.code, opened.message.split("`")[1], opened.fix) == ("CV083", "tests.conftest.db", REQUEST_SCHEMA)
    assert (entry.code, entry.fix) == ("CV054", findings.THROUGH_ASYNC)
    for name, old, new in (("test_a", test, by_hand), ("conftest", "db(engine)", "db(engine, kwik_schema)")):
        path = tmp_path / f"project/tests/{name}.py"
        path.write_text(path.read_text(encoding="utf-8").replace(old, new), encoding="utf-8")
    assert converted_again(tmp_path / "project", files) == []
    passed, said = run(tmp_path / "project", tmp_path / "two")
    assert passed == dict.fromkeys(found.passed, True), said


GIVES_ASYNC = (
    f"{FROM_KEPT}def test_session(session, idle):\n    assert idle\n    session.add(Book())\n    session.flush()\n"
    "    assert total(session)\n"
    "def test_untyped(session):\n    def flushed():\n        session.flush()\n        return session\n"
    "    assert untyped(flushed())\n"
    "def test_namespace(session):\n    assert of_context(SimpleNamespace(session=session))\n"
    "def test_mock(session):\n    assert of_context(MagicMock(session=session))\n"
    "def test_service(service):\n    assert service.run()\n"
    "def test_closure(get):\n    assert get()\n"
    "def test_shared(service, get, stored):\n    assert stored.id > 0\n"
    "class TestIn:\n    def test_method(self, session):\n        assert self.count(session)\n"
    "    def count(self, session):\n        return total(session)\n"
)
SHARED = (
    f"{FROM_KEPT}@pytest.fixture\ndef service(session):\n    session.flush()\n    return Service(session)\n"
    "@pytest.fixture\ndef get(session):\n    def _get():\n        session.flush()\n        return total(session)\n"
    "    return _get\n"
    "@pytest.fixture\ndef idle(session):\n    return Service(session)\n"
)


def through(found: Run) -> dict[str, str]:
    """Return the fixtures that the entry of each test names, by the name of the test."""
    said = {entry.message.split("`")[1]: entry.message for entry in found.project.entries if entry.code == "CV054"}
    pattern = r"an async session through the fixtures? (.+)$"
    return {test: "".join(re.findall(pattern, message)).replace("`", "") for test, message in said.items()}


def test_an_async_session_for_code_that_stays_sync(tmp_path: Path) -> None:
    """Each test is reported and left as it is: with sync fixtures in the place of those that it names, all pass."""
    deep = OWN.replace("with rolled_back_session(engine) as s:\n        yield s", "return create_session(engine)")
    files = with_kept(
        **{
            "conftest": PLUGIN + STORED + SHARED,
            "test_a": GIVES_ASYNC,
            "deep/conftest": deep,
            "deep/test_d": f"{FROM_KEPT}def test_own(session):\n    session.flush()\n    assert total(session)\n",
        }
    )
    found = converted_files(tmp_path, files)
    assert through(found) == {
        **{f"tests.test_a.test_{name}": "session" for name in ("session", "untyped", "namespace", "mock")},
        "tests.test_a.TestIn.test_method": "session",
        "tests.test_a.test_service": "service",
        "tests.test_a.test_closure": "get",
        "tests.deep.test_d.test_own": "session",
    }
    # What else it does with the session has no entry of its own.
    assert not any("flush" in entry.message for entry in found.project.entries)
    fixes = {entry.message.split("`")[1]: entry.fix for entry in found.project.entries if entry.code == "CV054"}
    assert [test for test, fix in fixes.items() if fix == findings.THROUGH_ASYNC] == ["tests.test_a.test_session"]
    assert found.text("tests/test_a.py") == GIVES_ASYNC
    assert found.text("tests/deep/test_d.py") in files["tests/deep/test_d.py"]
    assert "async def service(session):\n    await session.flush()\n" in found.text("tests/conftest.py")
    assert "    async def _get():\n        await session.flush()\n" in found.text("tests/conftest.py")
    assert found.passed == {name: name == "tests.test_a.test_shared" for name in found.passed}, found.said
    passes_when_followed(found, tmp_path, files)


OUT_OF_THE_ORIGINS = {
    "item": ("pair", "assert total(pair[0])"),
    "own_item": ("session", "pair = (session, 1)\n    assert total(pair[0])"),
    "unpacked": ("pair", "s, n = pair\n    assert total(s) == n"),
    "value": ("world", "assert total(world['db'])"),
    "own_value": ("session", "world = {'db': session}\n    assert total(world['db'])"),
    "listed": ("session", "found = [session]\n    assert total(found[0])"),
    "loop": ("session", "for s in [session]:\n        assert total(s)"),
    "attribute": ("session", "env = SimpleNamespace()\n    env.db = session\n    assert total(env.db)"),
    "on_fixture": ("session, env", "env.db = session\n    assert total(env.db)"),
    "next_to_one": ("session, get_session", "env = SimpleNamespace()\n    env.db = session\n    assert total(env.db)"),
    "next_to_an_object": ("session, admin_context", "env = Env()\n    env.db = session\n    assert total(env.db)"),
    "declared": ("session", "env = Env()\n    env.db = session\n    assert total(env.db)"),
    "star": ("session", "assert total(*[session])"),
    "stars": ("session", "assert total(**{'session': session})"),
    "partial": ("session", "assert partial(total, session)()"),
    "bound": ("bound", "assert bound()"),
    "method": ("get_total", "assert get_total()"),
    "context": ("session", "assert of_context(Context(session))"),
    "by_name": ("request", "assert total(request.getfixturevalue('session'))"),
    "made": ("get_session", "assert total(get_session())"),
    "wrapped": ("session", "assert total(Recorder(session))"),
    "bound_twice": ("pair", "s = 'x'\n    assert s\n    s = pair[0]\n    assert total(s)"),
    "mapped": ("session", "assert list(map(total, [session]))"),
    "untyped": ("pair", "assert untyped(pair[0])"),
    "whole_list": ("session", "assert first([session])"),
    "whole_tuple": ("pair", "assert first(pair)"),
    "whole_dict": ("world", "assert every(world)"),
}
"""What a test may do with its session on the way to code that stays sync, by a name, with the fixtures it needs."""
CERTAIN = {
    *("by_name", "context", "item", "listed", "loop", "made", "mapped", "own_item", "own_value", "star", "stars"),
    *("unpacked", "untyped", "value", "whole_dict", "whole_list", "whole_tuple"),
}
"""Those of them that are followed; for the others it is not known what the code gets."""
GIVE_ALONG = (
    "from functools import partial\n@pytest.fixture\ndef pair(session):\n    return session, 1\n"
    "@pytest.fixture\ndef world(session):\n    return {'db': session}\n"
    "@pytest.fixture\ndef bound(session):\n    return partial(total, session)\n"
    "@pytest.fixture\ndef get_total(session):\n    return Service(session).run\n"
    "@pytest.fixture\ndef get_session(session):\n    def _get():\n        return session\n    return _get\n"
    "@pytest.fixture\ndef env():\n    return SimpleNamespace()\n"
)


def test_an_async_session_that_is_not_followed(tmp_path: Path) -> None:
    """Such a test is reported as well: it may give the session to code that stays sync, and it does."""
    tests = "".join(f"def test_{name}({needs}):\n    {body}\n" for name, (needs, body) in OUT_OF_THE_ORIGINS.items())
    test = (
        "from app.kept import every, first\nfrom functools import partial\nclass Env:\n    db = None\n"
        "class Recorder:\n    def __init__(self, db):\n"
        f"        self.db = db\n    def scalar(self, q):\n        return self.db.scalar(q)\n{tests}"
    )
    files = with_kept(conftest=PLUGIN + FROM_KEPT + GIVE_ALONG, test_a=FROM_KEPT + test)
    found = converted_files(tmp_path, files)
    assert found.passed == dict.fromkeys(found.passed, False), found.said
    assert through(found) == {
        f"tests.test_a.test_{name}": "session" if needs == "request" else needs.partition(",")[0]
        for name, (needs, _) in OUT_OF_THE_ORIGINS.items()
    }
    doubtful = [entry.message.split("test_a.test_")[1].split("`")[0] for entry in found.project.entries]
    doubtful = [
        name
        for name, entry in zip(doubtful, found.project.entries, strict=True)
        if "may be given" in entry.message and str(entry.fix).endswith(findings.IF_NONE)
    ]
    assert set(doubtful) == OUT_OF_THE_ORIGINS.keys() - CERTAIN
    shared_fix = f"{findings.THROUGH_ASYNC}{findings.IF_NONE}"
    shared = [entry.message.split("`")[1] for entry in found.project.entries if entry.fix == shared_fix]
    assert shared == ["tests.test_a.test_next_to_one", "tests.test_a.test_next_to_an_object"]
    passes_when_followed(found, tmp_path, files)


MADE_IN_SIGHT = {
    "fake": ("", "assert total(Fake()) == 1"),
    "mock": ("", "assert total(MagicMock(**{'scalar.return_value': 1})) == 1"),
    "namespace": ("", "assert of_context(SimpleNamespace(session=Fake())) == 1"),
    "helper": ("", "assert total(made()) == 1"),
    "service": ("", "assert Service(Fake()).run() == 1"),
    "cast": ("", "assert total(cast(Session, Fake())) == 1"),
    "spec": ("", "db: Session = create_autospec(Session)\n    assert total(db)"),
    "plugin": ("monkeypatch", "assert total(monkeypatch.made) == 1"),
    "given": ("db", "assert total(db) == 1"),
    "library": ("other", "assert total(other) == 1"),
    "no_session": ("", "with pytest.raises(AttributeError):\n        total(None)"),
    "other_argument": ("stored", "assert described(Fake(), stored.id) == 1"),
    "default": ("", "assert by_default() == 1"),
    "own": ("row", "assert with_own(row) == 1"),
    "config": ("", "assert looked_up({'a': session})"),
    "literal": (
        "",
        "url = 'x'\n    assert by_url('x', url) == by_url(url, 1) == by_url(True, 1) == by_url(options=1, url=URL)",
    ),
    "setting": ("settings", "assert by_url(settings, 1) == 1"),
    "next_to_another": ("row", "assert of_context(SimpleNamespace(user=row, session=Fake())) == 1"),
    "in_a_mock": ("row", "assert of_context(MagicMock(user=row))"),
    "hidden": ("", "assert hidden(session) == 1"),
    "of_the_tests": ("row", "assert looked(row) == 1"),
    # The number that a fake is made with is not followed, and the fake is no session all the same.
    "of_a_fixture": ("fake", "assert total(fake) == 3"),
    "in_an_object": ("shelf", "assert total(shelf.session) == 3"),
    "next_to_a_book": ("world", "assert of_context(world) == 3"),
    "through_a_helper": ("stored", "assert stored\n    assert counted(Fake(3)) == 3"),
}
"""What the tests of sync code may give it that is no async session, with the fixtures they need."""


def test_what_is_no_async_session_next_to_one(tmp_path: Path) -> None:
    """The tests have the session of kwik as well, and use it: none of them is reported, and all are converted."""
    tests = "".join(
        f"def test_{name}({', '.join(filter(None, ['session', needs]))}):\n    session.flush()\n    {body}\n"
        for name, (needs, body) in MADE_IN_SIGHT.items()
    ).replace("def test_given", "@pytest.mark.parametrize('db', [Fake()])\ndef test_given")
    test = (
        "import copy\nfrom typing import cast\nfrom unittest.mock import create_autospec\n"
        "from sqlalchemy.orm import Session\n"
        "class Fake:\n    def __init__(self, rows=1):\n        self.rows = rows\n"
        "    def scalar(self, _):\n        return self.rows\ndef made():\n    return Fake()\n"
        "class Shelf:\n    def __init__(self, session):\n        self.session = session\n"
        "def counted(session):\n    return total(session)\n"
        "@pytest.fixture\ndef fake():\n    return Fake(3)\n"
        "@pytest.fixture\ndef shelf():\n    return Shelf(Fake(3))\n"
        "@pytest.fixture\ndef world(stored):\n    return SimpleNamespace(session=Fake(3), book=stored)\n"
        "pytest.MonkeyPatch.made = Fake()\n@pytest.fixture\ndef other():\n    return copy.copy(Fake())\n"
        f"@pytest.fixture\ndef row(session):\n    return copy.copy(1)\n{tests}"
    )
    more = (
        "from kwik.database import create_engine, create_session\n"
        "def hidden(session: Session):\n    def inner(session: Session):\n        return session.scalar(1)\n"
        "    return inner(Own())\n"
        "def looked_up(config):\n    return config.get('a')\n"
        "def by_url(url, options):\n    return total(create_session(create_engine(url)))\n"
        "import copy\ndef with_own(row):\n    return total(copy.copy(Own())) * row\n"
        "def described(session: Session, title):\n    return session.scalar(title)\n"
        "class Own:\n    def scalar(self, _):\n        return 1\n"
        "def by_default(session: Session = None):\n    return (session or Own()).scalar(1)\n"
    )
    own = "from app.kept import by_default, by_url, described, hidden, looked_up, with_own\n"
    own += "from tests.helpers import looked\nURL = 'x'\n"
    files = with_kept(conftest=PLUGIN + STORED, test_a=FROM_KEPT + own + test) | {
        "pyproject.toml": '[tool.kwik-migrate]\nkeep_sync = ["app.kept", "tests.helpers"]\n',
        "src/app/kept.py": KEPT + more,
        "tests/helpers.py": (
            "import copy\nfrom app.kept import Own, total\ndef looked(_):\n    return total(copy.copy(Own()))\n"
        ),
    }
    found = converted_files(tmp_path, files)
    assert found.entries == []
    assert found.text("tests/test_a.py").count("await session.flush()") == len(MADE_IN_SIGHT)
    assert found.passed == dict.fromkeys(found.passed, True), found.said


def test_a_test_with_a_session_of_its_own(tmp_path: Path) -> None:
    """It is left as it is, without an entry unless it uses the session of others as well, and passes with 2.0."""
    made = "s = create_session(create_engine(settings))"
    test = (
        f"def test_own(settings):\n    {made}\n    s.add(Book())\n    s.flush()\n    assert total(s) == 2\n"
        "def test_entered(settings, stored):\n    assert stored.id > 0\n"
        "    with create_session(create_engine(settings)) as s:\n        s.flush()\n        assert total(s) == 1\n"
        f"def test_inner(settings):\n    {made}\n    def count():\n        s.flush()\n        return total(s)\n"
        "    assert count() == 1\n"
    )
    both = (
        f"def test_both(settings, session):\n    session.flush()\n    {made}\n    s.flush()\n    assert total(s) == 1\n"
    )
    files = with_kept(conftest=PLUGIN + STORED, test_a=FROM_KEPT + test + both, test_b=USES_STORED)
    found = converted_files(tmp_path, files)
    assert found.text("tests/test_a.py") == FROM_KEPT + test + both
    assert [(entry.message.split("`")[1], entry.fix) for entry in found.project.entries] == [
        ("tests.test_a.test_both", "use `sync_session` in the place of `session`")
    ]
    assert found.passed == {name: name != "tests.test_a.test_both" for name in found.passed}, found.said
    passes_when_followed(found, tmp_path, files)


MAKES_OWN = "s = create_session(create_engine(settings))\n    s.flush()\n"
OWN_SYNC = OWN_FIXTURE.format("sync_session")


@pytest.mark.parametrize(
    ("test", "fix"),
    [
        # In an ``async def`` its factories make an async one, and its context refuses a sync one.
        (f"async def test_kept(settings):\n    {MAKES_OWN}    s.add(Book())\n    assert total(s) == 2\n", OWN_SYNC),
        (
            f"def test_kept(settings):\n    {MAKES_OWN}    assert of_context(Context(session=s)) == 1\n",
            f"{OWN_SYNC}{findings.NO_CONTEXT}",
        ),
        (
            f"async def test_kept(settings):\n    {MAKES_OWN}    assert of_context(Context(s)) == 1\n",
            f"{OWN_SYNC}{findings.NO_CONTEXT}",
        ),
        (
            (
                "def ask(s):\n    return of_context(Context(s))\n"
                f"def test_kept(settings):\n    {MAKES_OWN}    assert ask(s) == 1\n"
            ),
            f"{OWN_SYNC}{findings.NO_CONTEXT}",
        ),
        (
            (
                f"def test_kept(settings):\n    {MAKES_OWN}    def ask():\n"
                "        return of_context(Context(session=s))\n    assert ask() == 1\n"
            ),
            f"{OWN_SYNC}{findings.NO_CONTEXT}",
        ),
        # Nothing awaits what it does with the session that it asks for by name.
        (
            (
                "def test_kept(settings, request):\n    db = request.getfixturevalue('session')\n    db.flush()\n"
                f"    {MAKES_OWN}    assert total(s) == 1\n"
            ),
            "use `sync_session` in the place of `session`",
        ),
        # What a coroutine writes elsewhere is not seen through it, and what goes through it is.
        (
            f"def test_kept(settings, make):\n    make()\n    {MAKES_OWN}    assert total(s) == 1\n",
            f"{OWN_SYNC}, and {findings.AWAIT_COROUTINES}",
        ),
        (
            (
                "def test_kept(settings, make, session):\n    make()\n    session.flush()\n"
                f"    {MAKES_OWN}    assert total(s) == 1\n"
            ),
            f"{OWN_SYNC}, and {findings.AWAIT_COROUTINES}",
        ),
        # The context in this helper is for the coroutine, and gets an async session.
        (
            (
                "def added(db):\n    return crud_books.create(obj_in=Book(), context=Context(db))\n"
                f"def test_kept(settings, session):\n    assert added(session).id > 0\n    {MAKES_OWN}"
                "    assert total(s) == 1\n"
            ),
            f"{OWN_SYNC}, and {findings.AWAIT_COROUTINES}",
        ),
        (
            (
                "async def test_kept(settings, session):\n    session.flush()\n"
                f"    {MAKES_OWN}    assert total(s) == 1\n"
            ),
            f"{OWN_SYNC}, and {findings.AWAIT_COROUTINES}",
        ),
    ],
)
def test_a_test_whose_own_session_is_not_enough(tmp_path: Path, test: str, fix: str) -> None:
    """It fails with 2.0 as it is left, so it has an entry, and passes once that is followed."""
    files = with_kept(conftest=PLUGIN + STORED + MADE, test_a=FROM_KEPT + test, test_b=USES_STORED)
    found = converted_files(tmp_path, files)
    assert [(entry.code, entry.message.split("`")[1], entry.fix) for entry in found.project.entries] == [
        ("CV054", "tests.test_a.test_kept", fix)
    ]
    assert found.passed == {name: name != "tests.test_a.test_kept" for name in found.passed}, found.said
    passes_when_followed(found, tmp_path, files)


@pytest.mark.parametrize(
    "calls",
    [
        "crud_books.create(obj_in=Book(), context=Context(session=s))",
        "def add():\n        crud_books.create(obj_in=Book(), context=Context(session=s))\n    add()",
        "added(s)",
    ],
)
def test_a_coroutine_that_gets_the_session_of_a_test(tmp_path: Path, calls: str) -> None:
    """The sync code has to see what it writes there, so both go through one session."""
    helper = "def added(db):\n    crud_books.create(obj_in=Book(), context=Context(session=db))\n"
    test = f"{helper}def test_kept(settings):\n    {MAKES_OWN}    {calls}\n    assert total(s) == 2\n"
    files = with_kept(conftest=PLUGIN + STORED, test_a=FROM_KEPT + test, test_b=USES_STORED)
    found = converted_files(tmp_path, files)
    [entry] = [one for one in found.project.entries if one.code == "CV054"]
    assert (entry.message.split("`")[1], entry.fix) == ("tests.test_a.test_kept", findings.THROUGH_ASYNC)


@pytest.mark.parametrize("given", ["SimpleNamespace(session=s, user=None)", "s"])
def test_a_context_in_code_that_stays_sync(tmp_path: Path, given: str) -> None:
    """Kwik refuses its sync session in 2.0: with what the entry says in the place of the context, it works again."""
    source = (
        f"{KEPT}from types import SimpleNamespace\nfrom kwik.crud import Context\n"
        "from kwik.database import create_engine, create_session\n"
        "def nightly():\n    s = create_session(create_engine(1))\n    return of_context(Context(s))\n"
    )
    test = "from app.kept import nightly\ndef test_nightly():\n    assert nightly() == 1\n"
    files = with_kept(conftest=PLUGIN + STORED, test_a=test + USES_STORED) | {"src/app/kept.py": source}
    found = converted_files(tmp_path, files)
    assert found.passed == {name: name != "tests.test_a.test_nightly" for name in found.passed}, found.said
    [entry] = [one for one in found.project.result.entries if "app.kept.nightly" in one.message]
    assert (entry.code, entry.fix) == ("CV027", OTHER_OBJECT)
    new = source.replace("of_context(Context(s))", "total(s)" if given == "s" else f"of_context({given})")
    (tmp_path / "project/src/app/kept.py").write_text(new, encoding="utf-8")
    passed, said = run(tmp_path / "project", tmp_path / "two")
    assert passed == dict.fromkeys(found.passed, True), said


@pytest.mark.parametrize(
    ("test", "holder"),
    [
        (
            (
                "def test_kept(settings):\n    s = create_session(create_engine(settings))\n"
                "    assert of_context(Context(session=s)) == 1\n"
            ),
            "test_kept",
        ),
        (
            (
                "def made(settings):\n    s = create_session(create_engine(settings))\n"
                "    return of_context(Context(s))\ndef test_kept(settings):\n    assert made(settings) == 1\n"
            ),
            "made",
        ),
    ],
)
def test_a_context_in_a_test_that_uses_its_session_for_nothing_else(tmp_path: Path, test: str, holder: str) -> None:
    """The sync code gets a sync session, as before, but not through a context: the function that makes one says so."""
    files = with_kept(conftest=PLUGIN + STORED, test_a=FROM_KEPT + test, test_b=USES_STORED)
    found = converted_files(tmp_path, files)
    assert found.passed == {name: name != "tests.test_a.test_kept" for name in found.passed}, found.said
    [entry] = found.project.entries
    assert (entry.code, entry.message.split("`")[1], entry.fix) == ("CV027", f"tests.test_a.{holder}", OTHER_OBJECT)
    path = tmp_path / "project/tests/test_a.py"
    text = re.sub(r"Context\((session=)?s\)", "SimpleNamespace(session=s, user=None)", path.read_text(encoding="utf-8"))
    path.write_text(text, encoding="utf-8")
    assert converted_again(tmp_path / "project", files) == []
    passed, said = run(tmp_path / "project", tmp_path / "two")
    assert passed == dict.fromkeys(found.passed, True), said


@pytest.mark.parametrize(
    ("test", "fix"),
    [
        (
            (
                "def made(settings):\n    return create_session(create_engine(settings))\n"
                "def test_kept(settings):\n    s = made(settings)\n    s.flush()\n    assert total(s) == 1\n"
                "def test_other(settings):\n    made(settings).flush()\n"
            ),
            OWN_SYNC,
        ),
        (
            (
                f"def made(settings):\n    {MAKES_OWN}    return of_context(Context(session=s))\n"
                "def test_kept(settings):\n    assert made(settings) == 1\n"
            ),
            f"{OWN_SYNC}{findings.NO_CONTEXT}",
        ),
    ],
)
def test_a_session_that_a_helper_of_the_tests_makes(tmp_path: Path, test: str, fix: str) -> None:
    """It becomes async for the other tests, so it is not one that the test makes itself; nor is its context."""
    files = with_kept(conftest=PLUGIN + STORED, test_a=FROM_KEPT + test + USES_STORED)
    found = converted_files(tmp_path, files)
    [entry] = found.project.entries
    assert (entry.message.split("`")[1], entry.fix) == ("tests.test_a.test_kept", fix)
    assert found.passed == {name: name != "tests.test_a.test_kept" for name in found.passed}, found.said


def test_a_test_that_leads_to_no_session(tmp_path: Path) -> None:
    """What it gives is not known, but it is not the session of kwik."""
    test = "import copy\nclass Fake:\n    def scalar(self, _):\n        return 1\n"
    test += "def test_a(settings):\n    assert settings\n    assert total(copy.copy(Fake())) == 1\n"
    files = with_kept(conftest=PLUGIN + STORED, test_a=FROM_KEPT + test + USES_STORED)
    found = converted_files(tmp_path, files)
    assert (found.entries, found.passed) == ([], dict.fromkeys(found.passed, True))


def test_a_test_with_more_calls_than_are_followed(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    """It is not known then whether the session arrives, and nothing is silent."""
    monkeypatch.setattr(given_to_sync, "MAX_CALLS", 1)
    test = "def first(session):\n    return total(session)\ndef test_kept(session):\n    assert first(session) == 1\n"
    files = with_kept(conftest=PLUGIN, test_a=FROM_KEPT + test)
    found = converted_files(tmp_path, files)
    [entry] = found.project.entries
    assert "`app.kept.total`, and may be given an async session through the fixture `session`" in entry.message
    passes_when_followed(found, tmp_path, files)


@pytest.mark.parametrize(
    ("call", "by_hand", "fix"),
    [
        ("total(session)", "await session.run_sync(total)", findings.GIVE_SYNC),
        (
            "of_context(Context(session))",
            "await session.run_sync(lambda s: of_context(SimpleNamespace(session=s, user=None)))",
            f"{findings.GIVE_SYNC}{findings.NO_CONTEXT}",
        ),
    ],
)
def test_what_a_fixture_itself_gives_to_sync_code(tmp_path: Path, call: str, by_hand: str, fix: str) -> None:
    """The finding is at the fixture, which is converted: through the session, all that use it have the same one."""
    fixture = "@pytest.fixture\ndef checked(session):\n    session.flush()\n    assert {}\n    return session\n"
    test = "def test_a(checked):\n    checked.flush()\ndef test_b(checked):\n    assert checked.scalar(1) == 1\n"
    files = with_kept(conftest=PLUGIN + FROM_KEPT + fixture.format(call), test_a=test)
    found = converted_files(tmp_path, files)
    [entry] = found.project.entries
    assert (entry.message.split("`")[1], entry.fix) == ("tests.conftest.checked", fix)
    converted = fixture.replace("def", "async def").replace("session.flush()", "await session.flush()")
    assert found.text("tests/conftest.py").endswith(converted.format(call))
    path = tmp_path / "project/tests/conftest.py"
    text = path.read_text(encoding="utf-8").replace(call, by_hand)
    path.write_text(text, encoding="utf-8")
    passed, said = run(tmp_path / "project", tmp_path / "two")
    assert passed == dict.fromkeys(found.passed, True), said


@pytest.mark.parametrize(
    "test",
    [
        "def test_d(session):\n    crud_books.create(obj_in=1, context=MagicMock(session=session))\n    assert 1\n",
        (
            "def test_d(request):\n    given = MagicMock(session=request.getfixturevalue('session'))\n"
            "    crud_books.create(obj_in=1, context=given)\n    assert 1\n"
        ),
        "def test_d(admin_context):\n    assert admin_context\n",
        "@pytest.fixture\ndef own(admin_context):\n    return 1\ndef test_d(own):\n    assert own\n",
        "def test_d(stored):\n    assert stored\n",
    ],
)
def test_a_fake_that_async_code_gets(tmp_path: Path, test: str) -> None:
    """A coroutine, a fixture of kwik or a shared fixture uses it: it has to give an async session, and is reported."""
    found = converted_run(tmp_path, STORED, test_a=USES_STORED, test_d=FAKE + test)
    assert ("CV081", "tests.test_d.session") in found.entries


def test_an_override_that_gives_its_session_to_sync_code(tmp_path: Path) -> None:
    """Other fixtures of kwik need an async one, so it is converted, and the call has to go through the session."""
    conftest = (
        "from app.kept import total\n@pytest.fixture\ndef session(engine):\n    s = create_session(engine)\n"
        "    assert total(s)\n    yield s\n    s.close()\n"
    )
    found = converted_run(tmp_path, conftest + STORED, test_a=USES_STORED)
    assert "    s = create_async_session(engine)\n" in found.text("tests/conftest.py")
    assert "    yield s\n    await s.close()\n" in found.text("tests/conftest.py")
    [entry] = found.project.entries
    assert (entry.code, "it uses `app.kept.total`: it stays sync for" in entry.message) == ("CV081", True)
    converted = f"{CHECK_CONVERTED}: {USED_BY_KWIK}, and {MAKE_SESSION}"
    assert entry.fix == f"for `app.kept.total`, {findings.GIVE_SYNC}; {converted}; {REQUEST_SCHEMA}"
    path = tmp_path / "project/tests/conftest.py"
    path.write_text(path.read_text(encoding="utf-8").replace("total(s)", "await s.run_sync(total)"), encoding="utf-8")
    passed, said = run(tmp_path / "project", tmp_path / "two")
    assert passed == {"tests.test_a.test_stored": True}, said
