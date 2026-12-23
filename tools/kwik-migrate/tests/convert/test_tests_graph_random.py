"""
Random projects of tests and fixtures, converted and then run by pytest.

What they import stands for kwik and SQLAlchemy, of 1.x and of 2.0. Each project passes as it is written, with 1.x. Once
it is converted it runs with 2.0: a session or engine of the wrong kind raises, a coroutine that nothing awaits is an
error, and so every test that the analysis does not report, nor a fixture or function it uses, has to pass.
"""

import os
import random
import re
import subprocess
import sys
from collections.abc import Collection, Iterator
from pathlib import Path

import pytest
from kwik_migrate.convert import names
from kwik_migrate.convert.analysis import Analysis
from kwik_migrate.convert.config import Config
from kwik_migrate.convert.tests_graph import AGAIN, report

from .conftest import analyse_, write_files
from .follow import follow
from .snippets import convert_files
from .test_tests_graph import graph_of, of_tests

SEEDS = 24
UNIT = "tests/unit/test_unit.py"
"""The module of tests whose session is a fake."""
CREATE = "crud_books.create(obj_in=Book(), context=admin_context)"
IMPORTS = (
    "import functools\nimport pytest\nfrom app.crud import crud_books\n"
    "from app.kept import connected, of_context, total\nfrom app.models import Book\n"
    "from types import SimpleNamespace\nfrom kwik.crud import Context\n"
    "from kwik.database import create_engine, create_session\n"
    "from unittest.mock import MagicMock\n"
    "from kwik.models import Base\nfrom kwik.testing.fixtures import rolled_back_session\n"
    "module_fixture = pytest.fixture(scope='function')\n"
)
CONFIG = """[pytest]
asyncio_mode = auto
asyncio_default_fixture_loop_scope = session
asyncio_default_test_loop_scope = session
filterwarnings =
    error:coroutine '.*' was never awaited:RuntimeWarning
    error:(?s).*coroutine '.*' was never awaited:pytest.PytestUnraisableExceptionWarning
"""
APP = {
    "pyproject.toml": '[tool.kwik-migrate]\nkeep_sync = ["app.kept"]\n',
    "pytest.ini": CONFIG,
    "src/app/models.py": "from kwik.models import Base\nclass Book(Base): ...\n",
    "src/app/crud.py": (
        "from kwik.crud import AutoCRUD, UserCtx\nfrom app.models import Book\n"
        "class BooksCRUD(AutoCRUD[UserCtx, Book, Book, Book, int]): list_allowed_fields = set()\n"
        "crud_books = BooksCRUD()\n"
    ),
    "src/app/kept.py": (
        "from sqlalchemy import Engine\nfrom sqlalchemy.orm import Session\n"
        "def total(session: Session):\n    return session.scalar(1)\n"
        "def connected(engine: Engine):\n    with engine.connect():\n        return True\n"
        "def of_context(context):\n    return context.session.scalar(1)\n"
    ),
}

# -- what the projects import ----------------------------------------------------------------------------------

# ``{A}`` is ``async `` and ``{W}`` is ``await `` in 2.0, and nothing in 1.x; ``{new}`` hides a fixture of 2.0 there.
SESSIONS = """
import contextlib
import sqlalchemy

class Engine:
    is_async = {kind}
    def connect(self): return Session(self)
    begin = connect
    {A}def dispose(self): ...

class Session:
    is_async = {kind}
    def __init__(self, bind=None):
        assert bind.is_async is self.is_async
        # Nothing is committed: a session sees what is on its own connection, and the row that is there from the start.
        self.bind, self.new, self.rows = bind, [], ["the user of kwik"]
    def add(self, one): self.new.append(one)
    {A}def flush(self):
        while self.new:
            self.rows.append(self.new.pop(0))
            self.rows[-1].id = len(self.rows)
    {A}def scalar(self, _):
        {W}self.flush()
        return len(self.rows)
    {A}def close(self): ...
    {A}def run_sync(self, function, *args, **kwargs):
        same = sqlalchemy._sync.Session(sqlalchemy._sync.Engine())
        same.new, same.rows = self.new, self.rows
        return function(same, *args, **kwargs)
    {A}def __{a}enter__(self): return self
    {A}def __{a}exit__(self, *_): ...
"""
LIBRARIES = {
    "sqlalchemy/__init__.py": "from sqlalchemy._sync import Engine\n",
    "sqlalchemy/orm.py": "from sqlalchemy._sync import Session\n",
    "sqlalchemy/ext/__init__.py": "",
    "sqlalchemy/ext/asyncio.py": "from sqlalchemy._async import Engine as AsyncEngine, Session as AsyncSession\n",
    "kwik/__init__.py": "",
    "kwik/models.py": (
        "class MetaData:\n    def create_all(self, bind, checkfirst=True): assert bind.is_async is False\n"
        "    drop_all = create_all\n"
        "class Base:\n    metadata = MetaData()\n    id = 0\n"
    ),
    "kwik/crud.py": (
        "from sqlalchemy import _sync\n"
        "class Context:\n    def __init__(self, session, user=None):\n"
        "        if isinstance(session, {refused}): raise TypeError('Context needs an AsyncSession')\n"
        "        self.session, self.user = session, user\n"
        "UserCtx = Context\n"
        "class AutoCRUD:\n    def __class_getitem__(cls, _): return cls\n"
        "    {A}def create(self, *, obj_in, context):\n"
        "        context.session.add(obj_in)\n        {W}context.session.flush()\n        return obj_in\n"
    ),
    "kwik/database.py": (
        "from sqlalchemy import _async, _sync\n"
        "def create_engine(_): return _sync.Engine()\n"
        "def create_session(engine): return _sync.Session(engine)\n"
        "def create_async_engine(_): return _async.Engine()\n"
        "def create_async_session(engine): return _async.Session(engine)\n"
    ),
    "kwik/testing/__init__.py": "",
    "kwik/testing/fixtures.py": (
        "import contextlib, pytest\nfrom sqlalchemy import _async, _sync\nfrom kwik.crud import Context\n"
        "from kwik.models import Base\n"
        "@contextlib.{a}contextmanager\n{A}def rolled_back_session(engine): yield {module}.Session(engine)\n"
        "@pytest.fixture(scope='session')\ndef settings(): return 1\n"
        "@pytest.fixture(scope='session')\n{A}def engine(settings): return {module}.Engine()\n"
        "@pytest.fixture\n{A}def session(engine):\n"
        "    {A}with rolled_back_session(engine) as session: yield session\n"
        "@pytest.fixture\ndef admin_context(session): return Context(session)\n"
        "@pytest.fixture\ndef user_factory(session):\n    {A}def _make(**_):\n        user = Base()\n"
        "        session.add(user)\n        {W}session.flush()\n        return user\n    return _make\n"
        "@pytest.fixture{new}\ndef sync_session(): return _sync.Session(_sync.Engine())\n"
        "@pytest.fixture{new}\ndef sync_engine(): return _sync.Engine()\n"
        "@pytest.fixture{new}\n{A}def kwik_schema(engine): ...\n"
    ),
}


def libraries(root: Path, *, is_async: bool) -> Path:
    """Write what stands for kwik and SQLAlchemy, of 2.0 or of 1.x."""
    marks = {True: {"A": "async ", "a": "async", "W": "await ", "module": "_async", "new": ""}}
    marks[True] |= {"refused": "_sync.Session"}
    marks[False] = dict.fromkeys(marks[True], "") | {"module": "_sync", "new": "(name='only_in_2')", "refused": "()"}
    files = LIBRARIES | {"sqlalchemy/_sync.py": SESSIONS, "sqlalchemy/_async.py": SESSIONS}
    for name, text in files.items():
        own = name == "sqlalchemy/_async.py" or (is_async and name != "sqlalchemy/_sync.py")
        source = text.replace("{kind}", str(own)).replace("__{a}e", "__ae" if own else "__e")
        for mark, value in marks[own].items():
            source = source.replace(f"{{{mark}}}", value)
        path = root / name
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(source, encoding="utf-8")
    return root


# -- the projects ----------------------------------------------------------------------------------------------


class _Writer:
    """Writes random fixtures and the tests that use them."""

    def __init__(self, seed: int) -> None:
        self.rng = random.Random(seed)
        self.makers: list[str] = []
        """The fixtures so far that give a function."""
        self.books: list[str] = []
        """Those that give a book."""

    def happens(self, share: float) -> bool:
        """Return True for that share of the times."""
        return self.rng.random() < share

    def book(self) -> tuple[str, list[str]]:
        """Return an expression that gives a book, and the fixtures it needs."""
        found = [(CREATE, ["admin_context"]), ("Book()", []), ("user_factory()", ["user_factory"])]
        found += [(f"{name}()", [name]) for name in self.makers] * 2
        found += [(name, [name]) for name in self.books]
        found += [(f"[{name}() for _ in range(2)][0]", [name]) for name in self.makers]
        found += [(f"both({name})[1]", [name]) for name in self.makers]
        found += [(f"Box({name}).open()", [name]) for name in self.makers]
        found += [("both(user_factory)[0]", ["user_factory"]), ("Box(user_factory).open()", ["user_factory"])]
        found += [("added(admin_context)", ["admin_context"]), ("shelf.fill()", ["shelf"]), ("shelf()", ["shelf"])]
        found += [("maker_of(2)()", ["maker_of"])]
        return self.rng.choice(found)

    def maker(self, name: str) -> tuple[str, list[str]]:
        """Return the body of a fixture that gives a function, and the fixtures it needs."""
        value, needs = self.book()
        give = self.rng.choice(["return {}", "yield {}", "return functools.partial({})"]).format(f"_{name}")
        bodies = [
            (f"def _{name}():\n        return {value}\n    {give}", needs),
            (f"def _{name}():\n        return {value}\n    {give}", needs),
            (
                (
                    f"def _{name}():\n        one = Book()\n        session.add(one)\n        session.flush()\n"
                    f"        return one\n    {give}"
                ),
                ["session"],
            ),
            ("return added_here", []),
            *((f"return {other}", [other]) for other in self.makers),
            *((f"own = {other}\n    return own", [other]) for other in self.makers),
        ]
        return self.rng.choice(bodies[:3] + bodies[4:])

    def fixture(self, name: str, *, gives_maker: bool, in_class: bool = False) -> str:
        """Return a fixture, made in one of the ways there are."""
        if gives_maker:
            body, needs = self.maker(name)
        else:
            value, needs = self.book()
            body = self.rng.choice([f"return {value}", f"one = {value}\n    yield one", f"return {value}"])
            if self.happens(0.1):
                clean = self.rng.choice(FINALIZERS)
                body, needs = (
                    f"{clean}\n    {body}",
                    [*needs, *sorted({"request", "session", "admin_context"} - {*needs})],
                )
        if in_class:
            inner = body.replace("\n", "\n    ")
            return f"    @pytest.fixture\n    def {name}({', '.join(['self', *needs])}):\n        {inner}\n"
        ways = [
            ("@pytest.fixture\n", name, ""),
            ("@pytest.fixture()\n", name, ""),
            ("@module_fixture\n", name, ""),
            (f"@pytest.fixture(name='{name}')\n", f"{name}_impl", ""),
            ("", f"{name}_raw", f"{name} = pytest.fixture({name}_raw)\n"),
            ("@pytest.fixture\n", f"{name}_first", f"{name} = {name}_first\n"),
        ]
        before, function, after = self.rng.choice(ways)
        return f"{before}def {function}({', '.join(needs)}):\n    {body}\n{after}"

    def deeper(self, name: str, *, in_class: bool = False) -> str:
        """Return a fixture in the place of the one of that name, which it may use, and those that come before it."""
        makers, books = self.makers, self.books
        self.makers, self.books = ([one for one in found if int(one[1:]) <= int(name[1:])] for found in (makers, books))
        found = self.fixture(name, gives_maker=name in makers, in_class=in_class)
        self.makers, self.books = makers, books
        return found

    def kwik(self) -> str:
        """Return fixtures in the place of those of kwik."""
        found = ""
        if self.happens(0.5):
            made = "    e = create_engine(settings)\n"
            tables = self.rng.choice(
                ["", "    Base.metadata.create_all(e)\n", "    Base.metadata.create_all(bind=e)\n"]
            )
            end = self.rng.choice(["    return e\n", "    yield e\n    Base.metadata.drop_all(e)\n    e.dispose()\n"])
            found += f"@pytest.fixture(scope='session')\ndef engine(settings):\n{made}{tables}{end}"
        if self.happens(0.3):
            found += (
                "@pytest.fixture(autouse=True)\ndef tables(engine):\n    Base.metadata.create_all(engine)\n    yield\n"
            )
        if self.happens(0.5):
            found += self.session()
        if self.happens(0.3):
            value = self.rng.choice(["Book()", "added(admin_context)", CREATE])
            found += (
                "@pytest.fixture\ndef user_factory(admin_context):\n    def _user():\n"
                f"        return {value}\n    return _user\n"
            )
        return found

    def session(self, *, in_class: bool = False) -> str:
        """Return a fixture in the place of the session of kwik, or of another one farther out, that becomes async."""
        bodies = [
            "engine):\n    with rolled_back_session(engine) as s:\n        yield s\n",
            "engine):\n    s = create_session(engine)\n    yield s\n    s.close()\n",
            "engine):\n    return create_session(engine)\n",
            "session):\n    session.flush()\n    return session\n",
            "session):\n    session.add(Book())\n    yield session\n",
        ]
        source = f"@pytest.fixture\ndef session({'self, ' * in_class}{self.rng.choice(bodies)}"
        return "".join(f"    {line}\n" for line in source.splitlines()) if in_class else source

    def unit(self) -> str:
        """Return a module of tests with a fake in the place of the session, which some shared fixtures may get."""
        fake = self.rng.choice(["MagicMock()", "Fake()"])
        autouse = self.rng.choice(["", "(autouse=True)"])
        source = "class Fake:\n    def scalar(self, _):\n        return 1\n    def add(self, _): ...\n"
        source += "    def flush(self): ...\n"
        source += f"@pytest.fixture{autouse}\n"
        source += f"def session():\n    return {fake}\n"
        uses = ["assert session.scalar(1)", "assert total(session)", "assert total(Fake()) == 1", "assert session"]
        for number in range(3):
            source += f"def test_{number}(session):\n    {self.rng.choice(uses)}\n"
        if self.happens(0.3):
            shared = self.rng.choice([*self.makers, *self.books])
            source += f"def test_shared({shared}, session):\n    assert {shared}\n    assert session\n"
        return source

    def unittest(self) -> str:
        """Return a class of ``unittest`` that shares fixtures and helpers with the other tests."""
        maker = self.rng.choice(self.makers)
        uses = [
            "assert self.make().id >= 0",
            "one = self.make()\n        assert one.id >= 0",
            "assert added(self.context).id >= 0",
            "assert self._two()[0].id >= 0",
            "assert self.session.scalar(1)",
            "assert total(self.session)",
            "assert callable(self.make)",
        ]
        tests = "".join(f"    def test_{number}(self):\n        {self.rng.choice(uses)}\n" for number in range(3))
        return (
            f"import unittest\nclass Cases(unittest.TestCase):\n    @pytest.fixture(autouse=True)\n"
            f"    def setup(self, {maker}, admin_context, session):\n        self.make = {maker}\n"
            "        self.context = admin_context\n        self.session = session\n"
            f"    def _two(self):\n        return self.make(), self.make()\n{tests}"
        )

    def test(self, name: str, *, in_class: bool = False) -> str:  # noqa: C901
        """Return a test that uses some of the fixtures."""
        lines, needs = [], ["self"] if in_class else []
        for number in range(self.rng.randint(1, 3)):
            value, own = self.book()
            forms = [
                f"assert {value} is not None",
                f"one{number} = {value}\nassert one{number}.id >= 0",
                f"assert {value}.id >= 0",
                f"with pytest.raises(ZeroDivisionError):\n    {value}.id / 0 / 0",
            ]
            if self.makers:
                maker = self.rng.choice(self.makers)
                given = [
                    f"make = {maker}\nassert make().id >= 0",
                    f"assert request.getfixturevalue('{maker}')().id >= 0",
                    f"assert {maker} and callable({maker})",
                ]
                if self.happens(0.15):  # these are reported
                    given = [
                        f"assert list(map(lambda make: make(), [{maker}]))[0].id >= 0",
                        f"assert [{maker}][0]().id >= 0",
                        f"assert all({maker}().id >= 0 for _ in range(2))",
                        f"Holder.make = {maker}\nassert Holder.make().id >= 0",
                        f"STATE['make'] = {maker}\nassert STATE['make']().id >= 0",
                        f"assert first({maker}).id >= 0",
                        f"assert Tools(make={maker}).make().id >= 0",
                    ]
                if self.happens(0.5):
                    forms, own = [self.rng.choice(given)], [maker, "request"]
            if self.happens(0.15):
                forms, own = ["assert session.scalar(1)"], ["session"]
            elif self.happens(0.07):
                forms, own = ["assert total(session)"], ["session"]
            elif self.happens(0.15):
                forms, own = ["held.add(Book())\nheld.flush()", "assert held.scalar(1)"], ["held"]
            elif self.happens(0.25):
                forms, own = self.rng.choice(KEPT)
            lines += self.rng.choice(forms).split("\n")
            needs += own
        marks = []
        if self.happens(0.2):
            marks.append("@pytest.mark.parametrize(('n', 'given'), [(1, 2)], indirect=['given'])")
            lines.append("assert given.id >= n")
            needs += ["n", "given"]
        if self.happens(0.2):
            marks.append(f"@pytest.mark.usefixtures('{self.rng.choice([*self.makers, *self.books])}')")
        indent = "        " if in_class else "    "
        before = "".join(f"{indent[4:]}{mark}\n" for mark in marks)
        body = "".join(f"{indent}{line}\n" for line in lines)
        return f"{before}{indent[4:]}def {name}({', '.join(dict.fromkeys(needs))}):\n{body}"


HELPERS = (
    "def added(context):\n    return crud_books.create(obj_in=Book(), context=context)\n"
    "def both(make):\n    return make(), make()\n"
    "class Box:\n    def __init__(self, make):\n        self.make = make\n"
    "    def open(self):\n        return self.make()\n"
    "class Shelf:\n    def __init__(self, context):\n        self.context = context\n"
    "    def fill(self):\n        return added(self.context)\n    def __call__(self):\n        return self.fill()\n"
    "class Holder:\n    make = None\nSTATE = {}\ndef first(*makes):\n    return makes[0]()\n"
    "@dataclass\nclass Tools:\n    make: Any\n"
)
KEPT = (
    (["assert total(held) > 1"], ["held"]),
    (["held.flush()\nassert total(held) > 1"], ["held", "session"]),
    (["assert total(pair[0]) > 1", "s, n = pair\nassert total(s) > n"], ["pair"]),
    (["assert total(get_held()) > 1"], ["get_held"]),
    (["STATE['db'] = session\nassert total(STATE['db'])"], ["session"]),
    (["assert total(MagicMock(**{'scalar.return_value': 1}))"], ["held"]),
    (["session.add(Book())\nsession.flush()\nassert total(session) > 1"], ["session"]),
    ([f"assert {CREATE}.id > 0\nassert total(session) > 1"], ["admin_context", "session"]),
    (["assert connected(engine)", f"assert {CREATE}.id > 0\nassert connected(engine)"], ["admin_context", "engine"]),
    (["assert wrote is None\nassert total(held) > 2"], ["held", "wrote"]),
    (["assert of_context(Context(session)) > 0", "session.flush()\nassert connected(engine)"], ["session", "engine"]),
    (["assert of_context(admin_context) > 0"], ["admin_context"]),
)
"""
What a test may do with code that stays sync, and the fixtures it needs, which others share.

It is run on a session with one row more than there is on a connection of its own, where that is known.
"""
FINALIZERS = (
    "def fin():\n        session.add(Book())\n        session.flush()\n    request.addfinalizer(fin)",
    "@request.addfinalizer\n    def fin():\n        added(admin_context)",
    "request.addfinalizer(session.flush)",
)
"""What a fixture may do for the end of a test: these are reported."""
FIXED = (
    "@pytest.fixture\ndef shelf(admin_context):\n    return Shelf(admin_context)\n"
    "@pytest.fixture\ndef maker_of(admin_context):\n    def _maker(_):\n        def _made():\n"
    f"            return {CREATE}\n        return _made\n    return _maker\n"
    f"@pytest.fixture\ndef given(request, admin_context):\n    one = {CREATE}\n    one.id += request.param\n"
    "    return one\n"
    "@pytest.fixture\ndef held(session):\n    session.add(Book())\n    session.flush()\n    return session\n"
    "@pytest.fixture\ndef wrote(held):\n    held.add(Book())\n    held.flush()\n"
    "@pytest.fixture\ndef pair(held):\n    return held, 1\n"
    "@pytest.fixture\ndef get_held(held):\n    def _held():\n        held.flush()\n        return held\n"
    "    return _held\n"
)
"""Fixtures that every project has: one gives an object, one gets a parameter of the test, and some give the session."""


def name_in(source: str, name: str) -> str:
    """Return what a fixture is called in the module that makes it."""
    return name if re.search(rf"^(def )?{name}[ (]", source, re.MULTILINE) else f"{name}_impl"


def random_project(seed: int) -> dict[str, str]:
    """Return the files of a project with a conftest, one in a directory below, a plugin, and tests in each place."""
    writer = _Writer(seed)
    rng = writer.rng
    imports = f"{IMPORTS}from tests.helpers import STATE, Box, Holder, Shelf, Tools, added, both, first\n"
    plugin = writer.fixture("m0", gives_maker=True)
    writer.makers.append("m0")
    conftest = f"pytest_plugins = ('kwik.testing.fixtures', 'beside')\n{writer.kwik()}{FIXED}"
    for number in range(1, rng.randint(3, 6)):
        gives_maker = writer.happens(0.6)
        name = f"{'m' if gives_maker else 'b'}{number}"
        conftest += writer.fixture(name, gives_maker=gives_maker)
        (writer.makers if gives_maker else writer.books).append(name)
    top = "".join(writer.test(f"test_{number}") for number in range(4))

    in_class = "".join(writer.test(f"test_{number}", in_class=True) for number in range(2))
    name = rng.choice(writer.makers)
    own = writer.deeper(name, in_class=True) if writer.happens(0.5) else ""
    own += writer.session(in_class=True) if writer.happens(0.2) else ""
    top += (
        "class Base0:\n    def helper(self, context):\n        return added(context)\n"
        f"class TestIn(Base0):\n{own}"
        f"    @pytest.fixture(autouse=True)\n    def setup(self, {name}):\n        self.make = {name}\n{in_class}"
        "    def test_make(self):\n        assert self.make().id >= 0\n"
        "    def test_helper(self, admin_context):\n        assert self.helper(admin_context).id >= 0\n"
    )
    deeper = "".join(writer.deeper(name) for name in rng.sample([*writer.makers, *writer.books], rng.randint(0, 2)))
    renamed = rng.choice(writer.makers)
    fakes = writer.deeper(renamed).replace(f"name='{renamed}'", "scope='function'")
    deeper += f"from tests.fakes import {name_in(fakes, renamed)} as {renamed}\n" if writer.happens(0.4) else ""
    deeper += writer.session() if writer.happens(0.4) else ""
    return APP | {
        "tests/fakes.py": imports + fakes,
        "tests/helpers.py": (
            "from dataclasses import dataclass\nfrom typing import Any\n"
            f"from app.crud import crud_books\nfrom app.models import Book\n{HELPERS}"
        ),
        "tests/beside.py": imports + plugin,
        "tests/conftest.py": imports + conftest,
        "tests/test_top.py": imports + top,
        "tests/deep/conftest.py": imports + deeper,
        "tests/deep/test_deep.py": imports + "".join(writer.test(f"test_{number}") for number in range(3)),
        "tests/test_unittest.py": imports + writer.unittest(),
        UNIT: imports + writer.unit(),
    }


# -- the run ---------------------------------------------------------------------------------------------------


def run(root: Path, library: Path, *options: str) -> tuple[dict[str, bool], str]:
    """Run tests of a project with one of the libraries: tell for each whether it passed, and what pytest says."""
    paths = os.pathsep.join(map(str, (library, root / "src", root, root / "tests")))
    env = {name: value for name, value in os.environ.items() if not name.startswith(("PYTEST", "COV"))}
    command = [sys.executable, "-m", "pytest", "-q", "-rA", "--tb=short", "-p", "no:cacheprovider", "-p", "no:xdist"]
    done = subprocess.run(  # noqa: S603
        [*command, *options], cwd=root, env=env | {"PYTHONPATH": paths}, capture_output=True, text=True, check=False
    )
    found: dict[str, bool] = {}
    pattern = r"^(PASSED|FAILED|ERROR) tests/(\S+)\.py::([\w:]+)"
    for outcome, path, name in re.findall(pattern, done.stdout, re.MULTILINE):
        test = f"tests.{path.replace('/', '.')}.{name.replace('::', '.')}"
        found[test] = found.get(test, True) and outcome == "PASSED"
    return found, done.stdout + done.stderr


def node_id(test: str) -> str:
    """Return what pytest calls a test."""
    parts = test.split(".")
    place = next(place for place, part in enumerate(parts) if part.startswith("test_"))
    return f"{'/'.join(parts[: place + 1])}.py::{'::'.join(parts[place + 1 :])}"


def reported_tests(
    analysis: Analysis,
    config: Config,
    *,
    is_certain: bool,
    without: Collection[str] = (),
    others: Collection[str] = (),
) -> set[str]:
    """
    Return the tests that are reported, or that run a fixture or function that is.

    With ``is_certain`` they are those that a call in sight leads there, and nowhere else. The ``CV054`` of the tests in
    ``without`` does not count; ``others`` are functions that are reported as well.
    """
    symbols, functions = analysis.facts.symbols, analysis.facts.symbols.functions
    reported = {item.holder for item in analysis.blocked if item.code != "CV054" or item.holder not in without}
    # A fake that something async gets has to give an async object first.
    fakes = {entry.message.split("`")[1] for entry in report(analysis, config) if AGAIN in str(entry.fix)}
    reported |= {*others} if is_certain else {*others, *fakes}

    def is_run_for(function: str, test: str) -> bool:
        """Tell whether a function, or the fixture that it is in, may run for a test: others may have another one."""
        outer, own = (
            symbols.raw_functions[functions[one.partition(".<locals>.")[0]].scope] for one in (function, test)
        )
        if not symbols.is_run_by_pytest(outer):
            return True
        return not set(symbols.places_of(outer)).isdisjoint(symbols.places_of(own))

    found = set()
    for test, info in functions.items():
        if info.pytest_role == "fixture" or not symbols.is_run_by_pytest(symbols.raw_functions[info.scope]):
            continue
        pending, seen = [test], {test}
        while pending:
            following = set(run_by(analysis, pending.pop(), is_certain=is_certain)) - seen
            pending += sorted(name for name in following if is_run_for(name, test))
            seen.update(pending)
        if not reported.isdisjoint(seen):
            found.add(test)
    return found


def run_by(analysis: Analysis, function: str, *, is_certain: bool) -> Iterator[str]:
    """Yield what a function calls, and the fixtures that it requests, also through those of kwik."""
    facts, symbols, graph = analysis.facts, analysis.facts.symbols, graph_of(analysis)
    for one in facts.called.get(function, ()):
        others = facts.graph.overrides.get(one, ())
        yield from () if is_certain and others else (one, *others)
    if symbols.is_run_by_pytest(symbols.raw_functions[symbols.functions[function].scope]):
        requested = {one for name in graph.requests(function) for one in (name, *kwik_requests(name))}
        fixtures = [one for name in sorted(requested) for one in graph.filling(function, name)]
        yield from (one.function for one in fixtures if one is not None and one.function is not None)
    if not is_certain:
        # What a helper calls that also gets functions of kwik, and what a test keeps in a list.
        yield from (one for one in facts.fixtures.coroutines if one.startswith(f"{function}.<locals>."))
        kept = [one.function for one in facts.fixtures.passed_on if one.holder == function]
        yield from (one for one in kept if one in symbols.functions)


def kwik_requests(name: str) -> set[str]:
    """Return the fixtures that one of kwik requests, directly or through others of kwik."""
    requested = set(names.KWIK_REQUESTS.get(name, ()))
    return requested.union(*map(kwik_requests, requested))


@pytest.mark.parametrize("seed", range(SEEDS))
def test_a_random_project_of_fixtures(tmp_path: Path, seed: int) -> None:
    """Every test passes before. After, one passes if and only if nothing it uses is reported."""
    project, files = tmp_path / "project", random_project(seed)
    write_files(project, files)
    before, said = run(project, libraries(tmp_path / "one", is_async=False))
    assert before, said
    assert all(before.values()), said
    analysis, config = analyse_(project), Config.load(project)
    reported = reported_tests(analysis, config, is_certain=False)
    assert reported < before.keys(), said

    result = of_tests(convert_files(project, files))
    known = {"CV011", "CV020", "CV022", "CV030", "CV034", "CV054", "CV081", "CV083"}
    assert {entry.code for entry in result.entries} <= known
    library = libraries(tmp_path / "two", is_async=True)
    # What a reported test leaves behind is found when another one runs, so they run apart.
    ids = [node_id(test) for test in sorted(reported)]
    after, said = run(project, library, *(f"--deselect={one}" for one in ids))
    assert after == dict.fromkeys(before.keys() - reported, True), said
    failed, said = run(project, library, *ids) if ids else ({}, "")
    assert failed.keys() == reported, said
    # A fake may do as well as before for what is reported because of the session of the others.
    certain = {test for test in reported_tests(analysis, config, is_certain=True) if not test.startswith("tests.unit.")}
    assert not any(failed[test] for test in certain), said

    # What the entry of a test of sync code says is all that it needs for that, and changes nothing for the others.
    done = follow(result.entries, files)
    if done:
        still = reported_tests(analysis, config, is_certain=False, without=done)
        still |= reported_tests(analyse_(project), config, is_certain=False)
        ids = [node_id(test) for test in sorted(still)]
        after, said = run(project, library, *(f"--deselect={one}" for one in ids))
        assert after == dict.fromkeys(before.keys() - still, True), said
