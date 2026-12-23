"""Tests for the graph of the fixtures, and for what becomes async in tests and fixtures because of it."""

import ast
from dataclasses import replace
from pathlib import Path
from textwrap import dedent, indent

import libcst.matchers as m
import pytest
from kwik_migrate.convert import findings, names
from kwik_migrate.convert.analysis import analyse
from kwik_migrate.convert.calls import CallGraph
from kwik_migrate.convert.config import Config
from kwik_migrate.convert.manifest import Manifest
from kwik_migrate.convert.symbols import SymbolIndex
from kwik_migrate.convert.tests_graph import (
    AGAIN,
    CHECK_CONVERTED,
    GIVE_ASYNC,
    MAKE_SESSION,
    REQUEST_SCHEMA,
    USED_BY_KWIK,
    Fixture,
    FixtureGraph,
    graph_of,
)

from .conftest import (
    analyse_,
    check_invariants,
    convert,
    convert_with_entries,
    project,
    roots_of,
    write_files,
)
from .snippets import Project, convert_files

BOOKS = "tests/api/test_books.py"
CONFTEST = "tests/conftest.py"


# -- the fixture project ---------------------------------------------------------------------------------------


def test_only_tests_reaching_coroutines_become_async(convert_tests: Path) -> None:
    """A test that requests an async fixture and awaits nothing itself could stay as it is; so does a plain one."""
    out = convert(convert_tests)
    assert "async def test_list_books" in out[BOOKS]
    assert "async def test_parse_json" not in out[BOOKS]


def test_closure_fixture_and_callers(convert_tests: Path) -> None:
    """A function that a fixture returns becomes a coroutine, and the tests await what they call."""
    out = convert(convert_tests)
    assert "async def _make" in out[CONFTEST]
    assert "await make_book(" in out[BOOKS]


def test_base_class_helper_awaited(convert_tests: Path) -> None:
    """A helper of the base class of a test is awaited through ``self``."""
    assert "await self.create_book(" in convert(convert_tests)[BOOKS]


def test_retyped_fixture_override_converted_and_reported(convert_tests: Path) -> None:
    """What takes the place of a fixture of kwik with a new type gets that type, and is reported."""
    out, entries = convert_with_entries(convert_tests)
    assert "create_async_engine(" in out[CONFTEST]
    assert "await conn.run_sync(Base.metadata.create_all)" in out[CONFTEST]
    assert any(e.code == "CV081" and e.severity == "edit" for e in entries)


# -- what fixtures give ----------------------------------------------------------------------------------------

APP = {
    "src/app/models.py": "from kwik.models import Base\n\n\nclass Book(Base):\n    __tablename__ = 'books'\n",
    "src/app/crud.py": (
        "from kwik.crud import AutoCRUD, UserCtx\nfrom app.models import Book\n\n\n"
        "class BooksCRUD(AutoCRUD[UserCtx, Book, Book, Book, int]): ...\n\n\ncrud_books = BooksCRUD()\n"
    ),
    "src/app/services.py": (
        "from app.crud import crud_books\n\n\ndef add_book(context):\n"
        "    return crud_books.create(obj_in=1, context=context)\n"
    ),
}
IMPORTS = "import functools\nimport pytest\nfrom app.crud import crud_books\nfrom app.models import Book\n"
CREATE = "crud_books.create(obj_in=1, context=admin_context)"
MAKE = (
    "@pytest.fixture\ndef make_book(admin_context):\n    def _make(title='x'):\n"
    f"        return {CREATE}\n    {{}} _make\n"
)
MADE = MAKE.format("return")
"""A fixture that returns a function which creates a book."""
ASYNC_MADE = MADE.replace("def _make", "async def _make").replace("return crud", "return await crud")
TEST_FILE = "tests/test_m.py"


def converted(tmp_path: Path, conftest: str, test: str, **others: str) -> Project:
    """Convert a project whose tests are ``conftest`` and ``test``; both have the usual imports."""
    files = {f"tests/{name}.py": IMPORTS + text for name, text in others.items()}
    files |= {CONFTEST: IMPORTS + conftest, TEST_FILE: IMPORTS + test}
    return of_tests(convert_files(tmp_path, APP | files))


def of_tests(found: Project) -> Project:
    """
    Return a project without the entries of application code that stays sync, which other tests are about.

    No line has two of the others, but for a call that has to change and gives a mock, which has to change as well.
    """
    entries = [one for one in found.entries if one.code != "CV021" or "tests" in one.path.parts]
    places = [(one.path, one.line, "that is given here" in one.message) for one in entries]
    assert len(places) == len(set(places)), entries
    return replace(found, entries=entries)


def test_a_fixture_that_gives_several_functions_away(tmp_path: Path) -> None:
    """A place has one entry for all that the fixture may be there, and a function one for all places of the same."""
    keep = "@pytest.fixture\ndef kept(make_book):\n    STATE['make'] = make_book\n    STATE['other'] = make_book\n"
    in_class = indent(MADE, "    ").replace("make_book(", "make_book(self, ")
    test = f"class TestA:\n{in_class}    def test_a(self, kept): ...\n"
    found = converted(tmp_path, f"STATE = {{}}\n{MADE}{keep}", f"{test}def test_b(kept): ...\n")
    [entry] = found.entries
    assert entry.code == "CV011"
    assert "`tests.conftest.make_book.<locals>._make`" in entry.message
    assert (
        "`tests.test_m.TestA.make_book.<locals>._make` become coroutines, and in `tests.conftest.kept`" in entry.message
    )


def text_of(found: Project, name: str) -> str:
    """Return a module of the tests without the usual imports."""
    return found.files[name].removeprefix(IMPORTS)


@pytest.mark.parametrize(
    ("conftest", "test", "conftest_after", "test_after"),
    [
        # The function is returned, yielded, or bound to an argument first.
        (MADE, "def test_a(make_book):\n    assert make_book().title\n", ASYNC_MADE, "(await make_book()).title"),
        (MAKE.format("yield"), "def test_a(make_book):\n    make_book()\n", "async def _make", "await make_book()"),
        (
            MADE.replace("return _make", "return functools.partial(_make, 'y')"),
            "def test_a(make_book):\n    make_book()\n",
            "async def _make",
            "await make_book()",
        ),
        # It only uses a session, which is async because a test calls it.
        (
            (
                "@pytest.fixture\ndef make_book(session):\n    def _make():\n        book = Book()\n"
                "        session.add(book)\n        session.flush()\n        return book\n    return _make\n"
            ),
            "def test_a(make_book):\n    make_book()\n",
            "        await session.flush()\n",
            "await make_book()",
        ),
        # A variable, an attribute that a fixture of the class sets, and a request by name lead to it too.
        (MADE, "def test_a(make_book):\n    make = make_book\n    make()\n", ASYNC_MADE, "    await make()\n"),
        (
            MADE,
            (
                "class TestA:\n    @pytest.fixture(autouse=True)\n    def setup(self, make_book):\n"
                "        self.make = make_book\n    def test_a(self):\n        self.make()\n"
            ),
            ASYNC_MADE,
            "    async def test_a(self):\n        await self.make()\n",
        ),
        # The class may say that it has the attribute, without a value.
        (
            MADE,
            (
                "class TestA:\n    make: object\n    @pytest.fixture(autouse=True)\n    def setup(self, make_book):\n"
                "        self.make = make_book\n    def test_a(self):\n        self.make()\n"
            ),
            ASYNC_MADE,
            "    async def test_a(self):\n        await self.make()\n",
        ),
        (
            MADE,
            "def test_a(request, admin_context):\n    request.getfixturevalue('make_book')()\n",
            ASYNC_MADE,
            "    await request.getfixturevalue('make_book')()\n",
        ),
        # A helper gets it from the tests.
        (
            MADE,
            "def two(make):\n    return make(), make()\ndef test_a(make_book):\n    two(make_book)\n",
            ASYNC_MADE,
            (
                "async def two(make):\n    return await make(), await make()\n"
                "async def test_a(make_book):\n    await two(make_book)\n"
            ),
        ),
        # Another fixture calls it, gives a function that does, or gives it on.
        (
            f"{MADE}@pytest.fixture\ndef two(make_book):\n    return make_book(), make_book()\n",
            "def test_a(two):\n    assert two\n",
            "async def two(make_book):\n    return await make_book(), await make_book()\n",
            "\ndef test_a(two):\n    assert two\n",
        ),
        (
            (
                f"{MADE}@pytest.fixture\ndef make_two(make_book):\n    def _two():\n"
                "        return [make_book() for _ in range(2)]\n    return _two\n"
            ),
            "def test_a(make_two):\n    make_two()\n",
            "def make_two(make_book):\n    async def _two():\n        return [await make_book() for _ in range(2)]\n",
            "await make_two()",
        ),
        (
            f"{MADE}@pytest.fixture\ndef maker(make_book):\n    return make_book\n",
            "def test_a(maker):\n    maker()\n",
            "\ndef maker(make_book):\n    return make_book\n",
            "await maker()",
        ),
        # What it gives is a function of the application, a method of kwik, or an object that is called.
        (
            "from app.services import add_book\n@pytest.fixture\ndef add():\n    return add_book\n",
            "def test_a(add, admin_context):\n    add(admin_context)\n",
            "\ndef add():\n    return add_book\n",
            "await add(admin_context)",
        ),
        (
            "@pytest.fixture\ndef create():\n    return crud_books.create\n",
            "def test_a(create, admin_context):\n    create(obj_in=1, context=admin_context)\n",
            "\ndef create():\n    return crud_books.create\n",
            "await create(",
        ),
        (
            (
                f"class Maker:\n    def __call__(self, admin_context):\n        return {CREATE}\n"
                "@pytest.fixture\ndef maker():\n    return Maker()\n"
            ),
            "def test_a(maker, admin_context):\n    maker(admin_context)\n",
            "    async def __call__(self, admin_context):\n        return await crud",
            "await maker(admin_context)",
        ),
        # The factories of kwik are async callables.
        (
            "",
            "def test_a(user_factory):\n    assert user_factory(name='a').id\n",
            "",
            "(await user_factory(name='a')).id",
        ),
        (
            "@pytest.fixture\ndef admin(user_factory):\n    return user_factory(admin=True)\n",
            "def test_a(admin):\n    assert admin.id\n",
            "async def admin(user_factory):\n    return await user_factory(admin=True)\n",
            "\ndef test_a(admin):\n    assert admin.id\n",
        ),
        # An annotation that says less than the fixture does not hide it.
        (
            f"from collections.abc import Callable\n{MADE}",
            (
                "from collections.abc import Callable\nfrom typing import Protocol\nclass Make(Protocol):\n"
                "    def __call__(self, title: str) -> Book: ...\ndef test_a(make_book: Callable[..., Book]):\n"
                "    make_book()\ndef test_b(make_book: Make):\n    make_book('a')\n"
            ),
            ASYNC_MADE,
            (
                "async def test_a(make_book: Callable[..., Awaitable[Book]]):\n    await make_book()\n"
                "async def test_b(make_book: Make):\n    await make_book('a')\n"
            ),
        ),
        # What reaches no coroutine stays as it is, and so do its callers.
        (
            "@pytest.fixture\ndef make_book():\n    def _make():\n        return Book()\n    return _make\n",
            "def test_a(make_book):\n    make_book()\n",
            "\n    def _make():\n",
            "\ndef test_a(make_book):\n    make_book()\n",
        ),
    ],
)
def test_a_function_that_a_fixture_gives(
    tmp_path: Path, conftest: str, test: str, conftest_after: str, test_after: str
) -> None:
    """Whoever calls it awaits it, and nothing is reported."""
    found = converted(tmp_path, conftest, test)
    assert conftest_after in f"\n{text_of(found, CONFTEST)}"
    assert test_after in f"\n{text_of(found, TEST_FILE)}"
    assert found.codes == []


@pytest.mark.parametrize(
    ("before", "after"),
    [
        ("Callable[..., Book]", "Callable[..., Awaitable[Book]]"),
        ("Callable[[str], Book | None]", "Callable[[str], Awaitable[Book | None]]"),
        ("collections.abc.Callable[..., Book]", "collections.abc.Callable[..., Awaitable[Book]]"),
        ("Callable[[Callable[..., str]], Book]", "Callable[[Callable[..., str]], Awaitable[Book]]"),
        ("Callable", "Callable"),
        ("Any", "Any"),
    ],
)
def test_the_type_of_a_function_that_a_fixture_gives(tmp_path: Path, before: str, after: str) -> None:
    """A call of it gives something to await, in the fixture and wherever a test or another fixture asks for it."""
    header = "import collections.abc\nfrom collections.abc import Callable, Iterator\nfrom typing import Any\n"
    made = MADE.replace("def make_book(admin_context):", f"def make_book(admin_context) -> {before}:")
    assert made != MADE
    others = (
        f"@pytest.fixture\ndef other(make_book) -> Iterator[{before}]:\n    yield make_book\n"
        f"@pytest.fixture\ndef plain() -> {before}:\n    return lambda title: Book()\n"
    )
    test = (
        f"{header}def test_a(make_book: {before}, other: {before}, plain: {before}):\n"
        "    make_book('a')\n    other('a')\n    plain('a')\n"
    )
    found = converted(tmp_path, f"{header}{made}{others}", test)
    conftest = text_of(found, CONFTEST)
    assert f"def make_book(admin_context) -> {after}:" in conftest
    assert f"def other(make_book) -> Iterator[{after}]:" in conftest
    assert f"def plain() -> {before}:" in conftest
    assert f"def test_a(make_book: {after}, other: {after}, plain: {before}):" in text_of(found, TEST_FILE)


# -- fixtures in the place of those of kwik --------------------------------------------------------------------

DATABASE = (
    "import sqlalchemy\nfrom collections.abc import Iterator\nfrom kwik.database import create_engine, create_session\n"
    "from kwik.models import Base\nfrom kwik.testing.fixtures import rolled_back_session\n"
    "from sqlalchemy import Engine\nfrom sqlalchemy.orm import Session\npytest_plugins = ('kwik.testing.fixtures',)\n"
)
SCHEMA = "async with {} as conn:\n        await conn.run_sync(Base.metadata.{})\n"
CREATED = SCHEMA.format("e.begin()", "create_all")


def overriding(tmp_path: Path, conftest: str, test: str = "", **others: str) -> tuple[str, Project]:
    """Convert a conftest with the usual imports of a database, and return its new source without the imports."""
    found = converted(tmp_path, DATABASE + conftest, test, **others)
    return found.files[CONFTEST].partition("fixtures',)\n")[2], found


@pytest.mark.parametrize(
    ("before", "after"),
    [
        # What it makes is async, since the other fixtures of kwik use it; the rest follows.
        (
            "def engine(settings):\n    return create_engine(settings)\n",
            "def engine(settings):\n    return create_async_engine(settings)\n",
        ),
        (
            "def engine(settings) -> Engine:\n    return create_engine(settings)\n",
            "def engine(settings) -> AsyncEngine:\n    return create_async_engine(settings)\n",
        ),
        (
            (
                "def engine(settings) -> Iterator[Engine]:\n    e = create_engine(settings)\n"
                "    Base.metadata.create_all(e)\n    yield e\n    Base.metadata.drop_all(bind=e)\n    e.dispose()\n"
            ),
            (
                "async def engine(settings) -> AsyncIterator[AsyncEngine]:\n    e = create_async_engine(settings)\n"
                f"    {CREATED}    yield e\n    {SCHEMA.format('e.begin()', 'drop_all')}    await e.dispose()\n"
            ),
        ),
        (
            "def session(engine):\n    with rolled_back_session(engine) as s:\n        yield s\n",
            "async def session(engine):\n    async with rolled_back_session(engine) as s:\n        yield s\n",
        ),
        (
            "def session(engine):\n    s = create_session(engine)\n    yield s\n    s.close()\n",
            "async def session(engine):\n    s = create_async_session(engine)\n    yield s\n    await s.close()\n",
        ),
        (
            "def session(session):\n    session.flush()\n    return session\n",
            "async def session(session):\n    await session.flush()\n    return session\n",
        ),
        # The functions in the place of kwik's factories are async callables, whatever they do.
        (
            "def user_factory(session):\n    def _make(**values):\n        return User(**values)\n    return _make\n",
            (
                "def user_factory(session):\n    async def _make(**values):\n        return User(**values)\n"
                "    return _make\n"
            ),
        ),
    ],
)
def test_a_fixture_in_the_place_of_a_retyped_one(tmp_path: Path, before: str, after: str) -> None:
    """It gives what kwik's gives in 2.0, and is one edit to look at."""
    scope = "@pytest.fixture(scope='session')\n"
    out, found = overriding(tmp_path, scope + before)
    assert out == scope + after
    [entry] = found.entries
    assert (entry.code, entry.severity, entry.family) == ("CV081", "edit", "test")
    assert (entry.path, entry.line) == (tmp_path / CONFTEST, (IMPORTS + DATABASE + scope).count("\n") + 1)


@pytest.mark.parametrize(
    ("before", "after"),
    [
        # Other arguments go to the function, and a connection runs it itself.
        (
            "    Base.metadata.create_all(engine, tables=[Book.__table__], checkfirst=False)\n",
            (
                "    async with engine.begin() as conn:\n"
                "        await conn.run_sync(Base.metadata.create_all, tables=[Book.__table__], checkfirst=False)\n"
            ),
        ),
        (
            "    with engine.begin() as c:\n        Base.metadata.create_all(c)\n",
            "    async with engine.begin() as c:\n        await c.run_sync(Base.metadata.create_all)\n",
        ),
        # The name is one that the function does not have, and comments stay.
        (
            "    # the tables\n    Base.metadata.create_all(engine)  # all\n    conn = 1\n",
            (
                "    # the tables\n    async with engine.begin() as connection:  # all\n"
                "        await connection.run_sync(Base.metadata.create_all)\n    conn = 1\n"
            ),
        ),
        (
            "    Base.metadata.create_all(\n        engine,  # of kwik\n        checkfirst=False,\n    )\n",
            (
                "    # of kwik\n    async with engine.begin() as conn:\n"
                "        await conn.run_sync(Base.metadata.create_all, checkfirst=False)\n"
            ),
        ),
        (
            "    if engine:\n        Base.metadata.reflect(engine)\n",
            (
                "    if engine:\n        async with engine.begin() as conn:\n"
                "            await conn.run_sync(Base.metadata.reflect)\n"
            ),
        ),
    ],
)
def test_tables_on_an_async_engine(tmp_path: Path, before: str, after: str) -> None:
    """A fixture that creates tables on the engine of kwik does so through a connection."""
    start = "@pytest.fixture\n{}def tables(engine):\n"
    out, found = overriding(tmp_path, start.format("") + before)
    assert out == start.format("async ") + after
    # What only reads the tables needs them there.
    assert found.codes == ["CV083"] * ("create_all" not in before)
    stats = found.result.stats[tmp_path / CONFTEST]
    assert (stats.functions_converted, stats.awaits_inserted) == (1, 1)


def test_tables_that_a_function_of_a_fixture_drops(tmp_path: Path) -> None:
    """The function that the fixture gives becomes a coroutine, as a test calls it."""
    fixture = (
        "@pytest.fixture\ndef reset(engine):\n    def _reset():\n        Base.metadata.drop_all(engine)\n"
        "    return _reset\n"
    )
    out, found = overriding(tmp_path, fixture, "def test_a(reset):\n    reset()\n")
    assert "\ndef reset(engine):\n    async def _reset():\n        async with engine.begin() as conn:\n" in out
    assert "async def test_a(reset):\n    await reset()\n" in found.files[TEST_FILE]


@pytest.mark.parametrize(
    "conftest",
    [
        # Nothing async uses these engines.
        (
            "@pytest.fixture\ndef own(settings):\n    e = sqlalchemy.create_engine('x')\n"
            "    Base.metadata.create_all(e)\n    return e\n"
        ),
        (
            "@pytest.fixture\ndef own(settings):\n    e = create_engine(settings)\n"
            "    Base.metadata.create_all(e)\n    return e\n"
        ),
        "@pytest.fixture\ndef own(sync_engine):\n    Base.metadata.create_all(sync_engine)\n",
    ],
)
def test_tables_on_a_sync_engine(tmp_path: Path, conftest: str) -> None:
    """They are created as before."""
    out, found = overriding(tmp_path, conftest)
    assert (out, found.codes) == (conftest, [])


@pytest.mark.parametrize(
    "body",
    [
        "    return lambda: Base.metadata.drop_all(engine)\n",
        "    done = Base.metadata.create_all(engine)\n",
        "    if engine: Base.metadata.create_all(engine)\n",
        "    Base.metadata.create_all(engine); print(1)\n",
        "    Base.metadata.create_all(*[engine])\n",
    ],
)
def test_tables_that_are_left(tmp_path: Path, body: str) -> None:
    """Another form of the call is not rewritten, and stays a finding of the analysis when the engine is known."""
    source = f"@pytest.fixture\ndef tables(engine):\n{body}"
    out, _ = overriding(tmp_path, source)
    assert out == source
    analysis = analyse_(tmp_path)
    assert [item.code for item in analysis.blocked] == ["CV030"] * ("*[" not in body)
    assert analysis.table_sites == {}


@pytest.mark.parametrize(
    ("conftest", "expected"),
    [
        ("@pytest.fixture\ndef settings():\n    return 1\n", ["CV082"]),
        ("@pytest.fixture\ndef kwik_app(settings):\n    return Kwik(settings)\n", ["CV082"]),
        ("@pytest.fixture\ndef sync_session():\n    return 1\n", ["CV082"]),
        ("@pytest.fixture(name='settings')\ndef own():\n    return 1\n", ["CV082"]),
        ("def own():\n    return 1\nsettings = pytest.fixture(own)\n", ["CV082"]),
        ("settings = pytest.fixture(dict)\n", ["CV082"]),
        ("from tests.fakes import fake as settings\n", ["CV082"]),
        ("from kwik.testing.fixtures import settings\n", []),
        ("@pytest.fixture\ndef other():\n    return 1\n", []),
        # A client that a test builds by hand has a finding of its own, but not one that changes kwik's.
        (
            (
                "from fastapi.testclient import TestClient\n@pytest.fixture\ndef client(kwik_app):\n"
                "    return TestClient(kwik_app.app)\n"
            ),
            [],
        ),
        ("@pytest.fixture\ndef client(client):\n    client.headers['x'] = 'y'\n    return client\n", ["CV081"]),
        # A session made by hand stays sync, and so does what uses it.
        ("@pytest.fixture\ndef session():\n    return Session(sqlalchemy.create_engine('x'))\n", ["CV081"]),
        ("@pytest.fixture\ndef session():\n    return object()\n", ["CV081"]),
        ("@pytest.fixture\ndef session(sync_session):\n    return sync_session\n", ["CV081"]),
        # These are of 2.0 already.
        ("@pytest.fixture\nasync def session(session):\n    await session.flush()\n    return session\n", []),
        ("@pytest.fixture\ndef user_factory():\n    async def _make(): ...\n    return _make\n", []),
        (
            (
                "from sqlalchemy.ext.asyncio import AsyncSession\n@pytest.fixture\nasync def session(engine):\n"
                "    session = AsyncSession(engine)\n    async with session as session:\n        yield session\n"
            ),
            [],
        ),
    ],
)
def test_which_overrides_are_reported(tmp_path: Path, conftest: str, expected: list[str]) -> None:
    """One with a new type is an edit, any other one is to be looked at."""
    fakes = "@pytest.fixture\ndef fake():\n    return 1\n"
    _, found = overriding(tmp_path, conftest, fakes=fakes)
    assert found.codes == expected


@pytest.mark.parametrize(
    ("conftest", "fix"),
    [
        # The other fixtures of kwik use an engine and a session, and its client only takes a session of one kind.
        ("def engine(settings):\n    return create_engine(settings)\n", f"{CHECK_CONVERTED}: {USED_BY_KWIK}"),
        ("def session(session):\n    session.flush()\n    return session\n", f"{CHECK_CONVERTED}: {USED_BY_KWIK}"),
        (
            "def session(engine):\n    with rolled_back_session(engine) as s:\n        yield s\n",
            f"{CHECK_CONVERTED}: {USED_BY_KWIK}",
        ),
        (
            "def session(engine):\n    return create_session(engine)\n",
            f"{CHECK_CONVERTED}: {USED_BY_KWIK}, and {MAKE_SESSION}",
        ),
        ("def session():\n    return object()\n", f"{MAKE_SESSION}, and {AGAIN}"),
        ("def engine():\n    return object()\n", f"{GIVE_ASYNC}, and {AGAIN}"),
        # None of them requests a factory.
        ("def user_factory():\n    def _make():\n        return 1\n    return _make\n", CHECK_CONVERTED),
        ("def client(client):\n    return client\n", CHECK_CONVERTED),
    ],
)
def test_what_to_do_with_an_override(tmp_path: Path, conftest: str, fix: str) -> None:
    """The entry says who else uses what the fixture gives, and how a session has to be made."""
    _, found = overriding(tmp_path, f"@pytest.fixture\n{conftest}")
    [entry] = found.entries
    assert (entry.code, entry.fix) == ("CV081", fix)


def test_an_override_with_more_than_the_conversion_can_do(tmp_path: Path) -> None:
    """The engine is async all the same, as kwik uses it, and what needs a sync one is a finding."""
    fixture = (
        "@pytest.fixture\ndef engine(settings):\n    e = create_engine(settings)\n    sqlalchemy.inspect(e)\n"
        "    return e\n"
    )
    out, found = overriding(tmp_path, fixture)
    assert out == fixture.replace("create_engine", "create_async_engine")
    assert found.codes == ["CV081", "CV030"]
    write_files(tmp_path / "again", APP | {CONFTEST: IMPORTS + DATABASE + fixture})
    analysis = analyse_(tmp_path / "again")
    assert [(item.code, item.target) for item in analysis.blocked] == [("CV030", "inspect")]


def test_a_factory_that_cannot_be_a_coroutine(tmp_path: Path) -> None:
    """A generator in the place of one of kwik's factories stays one."""
    fixture = "@pytest.fixture\ndef user_factory():\n    def _make():\n        yield 1\n    return _make\n"
    out, found = overriding(tmp_path, fixture)
    assert out == fixture
    assert [(entry.code, entry.fix) for entry in found.entries] == [("CV081", f"{GIVE_ASYNC}, and {AGAIN}")]


def test_tables_on_an_engine_that_an_async_session_uses(tmp_path: Path) -> None:
    """An engine that is not in the place of kwik's becomes async because of the session that is made of it."""
    fixtures = (
        "@pytest.fixture\ndef own(settings):\n    e = create_engine(settings)\n    Base.metadata.create_all(e)\n"
        "    return e\n@pytest.fixture\ndef db(own):\n    with rolled_back_session(own) as s:\n        yield s\n"
    )
    out, found = overriding(tmp_path, fixtures)
    assert f"async def own(settings):\n    e = create_async_engine(settings)\n    {CREATED}    return e\n" in out
    assert found.codes == []


def test_an_override_that_is_kept_sync(tmp_path: Path) -> None:
    """The setting keeps the fixture as it is, and the report says what kwik's gives."""
    engine = "@pytest.fixture\ndef engine(settings):\n    return create_engine(settings)\n"
    files = APP | {
        "pyproject.toml": '[tool.kwik-migrate]\nkeep_sync = ["tests.conftest"]\n',
        CONFTEST: IMPORTS + DATABASE + engine,
    }
    found = convert_files(tmp_path, files)
    assert found.files[CONFTEST] == files[CONFTEST]
    [entry] = found.entries
    assert (entry.code, entry.fix) == ("CV081", f"{GIVE_ASYNC}, and {AGAIN}")


def test_a_test_of_unittest(tmp_path: Path) -> None:
    """A fixture can run for it, but it cannot await what the fixture gives."""
    test = (
        "import unittest\nclass TestA(unittest.TestCase):\n    @pytest.fixture(autouse=True)\n"
        "    def setup(self, make_book):\n        self.make = make_book\n"
        "    def test_a(self):\n        self.make()\n"
    )
    found = converted(tmp_path, MADE, test)
    assert text_of(found, TEST_FILE) == test
    assert found.codes == ["CV054"]


def test_a_test_of_unittest_whose_session_is_not_known(tmp_path: Path) -> None:
    """The annotation of the attribute does not make it the async one of kwik."""
    test = (
        "import unittest\nfrom sqlalchemy.orm import Session\nfrom vendor import make\n"
        "@pytest.fixture\ndef session():\n    return make()\n"
        "class TestA(unittest.TestCase):\n    session: Session\n    @pytest.fixture(autouse=True)\n"
        "    def setup(self, session):\n        self.session = session\n"
        "    def test_a(self):\n        self.session.flush()\n"
    )
    found = converted(tmp_path, "", test)
    assert (text_of(found, TEST_FILE), found.codes) == (test, [])


@pytest.mark.parametrize(
    ("conftest", "of_kwik"),
    [
        (
            (
                "@pytest.fixture\ndef user_factory(session):\n    total(session)\n    def _make():\n"
                "        session.flush()\n    return _make\n"
            ),
            "which gives an async callable in 2.0",
        ),
        ("@pytest.fixture\ndef auth_store(session):\n    return total(session)\n", "`auth_store`; it uses"),
    ],
)
def test_an_override_that_gives_its_session_to_sync_code(tmp_path: Path, conftest: str, of_kwik: str) -> None:
    """It has one entry, which says both things, also in the next run."""
    files = {
        "pyproject.toml": '[tool.kwik-migrate]\nkeep_sync = ["app.kept"]\n',
        "src/app/kept.py": KEPT,
        CONFTEST: f"{IMPORTS}from app.kept import total\n{conftest}",
        TEST_FILE: "def test_a(user_factory, auth_store): ...\n",
    }
    for _ in range(2):
        found = of_tests(convert_files(tmp_path, APP | files))
        [entry] = found.entries
        assert entry.code == "CV081"
        assert of_kwik in entry.message
        assert "it uses `app.kept.total`" in entry.message
        assert str(entry.fix).startswith(f"for `app.kept.total`, {findings.GIVE_SYNC}")
        files |= found.files


def test_an_override_outside_the_tests(tmp_path: Path) -> None:
    """It has the entry for that, and is no override until it is converted."""
    plugin = "@pytest.fixture\ndef session(session):\n    session.flush()\n    return session\n"
    files = {
        "src/app/plugin.py": IMPORTS + plugin,
        CONFTEST: "pytest_plugins = ['kwik.testing.fixtures', 'app.plugin']\n",
        TEST_FILE: "def test_a(session): ...\n",
    }
    found = of_tests(convert_files(tmp_path, APP | files))
    assert [(entry.code, entry.path.name) for entry in found.entries] == [("CV011", "plugin.py")]


def test_no_override_without_the_fixtures_of_kwik(tmp_path: Path) -> None:
    """A project that does not load kwik's fixtures only has its own."""
    conftest = (
        "from kwik.database import create_engine\nfrom kwik.models import Base\n"
        "@pytest.fixture\ndef settings():\n    return 1\n"
        "@pytest.fixture\ndef engine(settings):\n    e = create_engine(settings)\n"
        "    Base.metadata.create_all(e)\n    return e\n"
    )
    found = converted(tmp_path, conftest, "def test_a(engine):\n    assert engine\n")
    assert (text_of(found, CONFTEST), found.codes) == (conftest, [])


OPENED = "@pytest.fixture\ndef db(engine):\n    with rolled_back_session(engine) as s:\n        yield s\n"


@pytest.mark.parametrize(
    ("conftest", "test", "expected"),
    [
        ("", "def test_a(engine):\n    with engine.connect():\n        ...\n", ["test_a"]),
        ("", "async def test_a(engine, settings, monkeypatch): ...\n", ["test_a"]),
        ("", "def test_a(request):\n    assert request.getfixturevalue('engine')\n    ...\n", ["test_a"]),
        ("", "@pytest.mark.usefixtures('engine')\ndef test_a(settings): ...\n", ["test_a"]),
        (
            "",
            (
                "import unittest\n@pytest.mark.usefixtures('engine')\nclass A(unittest.TestCase):\n"
                "    def test_a(self): ...\n"
            ),
            ["A.test_a"],
        ),
        ("from kwik.testing.fixtures import engine as eng\n", "def test_a(eng): ...\n", ["test_a"]),
        # The fixture that gets it has the entry, and not what requests that one.
        (OPENED, "def test_a(db): ...\ndef test_b(db, session): ...\n", ["db"]),
        (OPENED, "def test_a(db, engine): ...\ndef test_b(db, engine, admin_user): ...\n", ["db", "test_a"]),
        ("@pytest.fixture(autouse=True)\ndef always(engine):\n    yield\n", "def test_a(settings): ...\n", ["always"]),
        # One that is overridden may lead nowhere.
        (
            "@pytest.fixture\ndef regular_user():\n    return 1\n",
            "def test_a(engine, regular_user): ...\n",
            ["regular_user", "test_a"],
        ),
        # These have the tables created, by a fixture of kwik or of the project that leads to ``kwik_schema``.
        *(
            ("", f"def test_a(engine, {name}): ...\n", [])
            for name in ("session", "admin_context", "client", "user_factory", "sync_engine", "kwik_schema")
        ),
        ("", "def test_a(engine, request):\n    request.getfixturevalue('admin_user')\n", []),
        ("", "@pytest.mark.usefixtures('regular_user')\ndef test_a(engine): ...\n", []),
        ("@pytest.fixture(autouse=True)\ndef always(session):\n    yield\n", "def test_a(engine): ...\n", []),
        ("@pytest.fixture\ndef row(session):\n    return 1\n", "def test_a(engine, row): ...\n", []),
        # What the project has in the place of that one is there for the tables too.
        (
            "@pytest.fixture\ndef kwik_schema(engine):\n    yield\n",
            "def test_a(engine, kwik_schema): ...\n",
            ["kwik_schema"],
        ),
        # So do these themselves, in a function in them, in a helper, or in a fixture that they request.
        ("", "def test_a(engine):\n    Base.metadata.create_all(engine)\n", []),
        (
            "",
            (
                "async def test_a(engine):\n    async with engine.begin() as conn:\n"
                "        await conn.run_sync(Base.metadata.create_all)\n"
            ),
            [],
        ),
        # The helper has an entry of its own, since nothing in it says what it gets.
        (
            "",
            "def tables(e):\n    Base.metadata.create_all(bind=e)\ndef test_a(engine):\n    tables(engine)\n",
            ["tables"],
        ),
        (
            (
                "@pytest.fixture\ndef reset(engine):\n    def _reset():\n        Base.metadata.drop_all(engine)\n"
                "        Base.metadata.create_all(engine)\n    return _reset\n"
            ),
            "def test_a(engine, reset): ...\n",
            [],
        ),
        # The engine is another one, or the function takes the place of a fixture of kwik.
        ("", "def test_a(sync_engine, settings): ...\n", []),
        (OPENED.replace("db", "session"), "def test_a(session): ...\n", ["session"]),
        (
            (
                "@pytest.fixture\ndef engine(settings):\n    e = create_engine(settings)\n"
                "    Base.metadata.create_all(e)\n    return e\n"
            ),
            "def test_a(engine): ...\n",
            ["engine"],
        ),
        ("@pytest.fixture\ndef engine(engine):\n    return engine\n", "def test_a(engine): ...\n", ["engine"]),
    ],
)
def test_the_engine_of_kwik_without_its_tables(tmp_path: Path, conftest: str, test: str, expected: list[str]) -> None:
    """In 1.x it created them: what gets nothing that does so in 2.0 has one entry, and none once that is followed."""
    source = f"from kwik.models import Base\n{test.replace('...', 'Book')}"  # each test names a table
    _, found = overriding(tmp_path, conftest, source)
    entries = [(entry.code, entry.message.split("`")[1].split(".", 2)[2], entry.fix) for entry in found.entries]
    assert [name for _, name, _ in entries] == expected
    of_others = {"session", "engine", "regular_user", "kwik_schema", "tables"}
    assert [(name, fix) for code, name, fix in entries if code == "CV083"] == [
        (name, REQUEST_SCHEMA) for name in expected if name not in of_others
    ]
    # What takes the place of the fixtures for the tables themselves has nothing to request.
    lacking = {name for _, name, fix in entries if name in of_others and (fix or "").endswith(REQUEST_SCHEMA)}
    assert lacking <= {"session"}


COUNT = "def count(e: Engine):\n    with e.connect() as c:\n        return c.scalar(select(Book))\n"
UNUSED = "def helper(e):\n    def count():\n        return e.connect().scalar(select(Book))\n    return {}\n"
"""A helper that defines a function which uses a table."""


@pytest.mark.parametrize(
    ("test", "is_used"),
    [
        ("def test_a(engine):\n    create_session(engine).scalar(select(Book))\n", True),
        ("def test_a(engine):\n    create_session(engine).add(models.User(id=1))\n", True),
        ("def test_a(engine):\n    crud_users.get(entity_id=1, context=Context(create_session(engine)))\n", True),
        ("def test_a(engine):\n    assert sqlalchemy.inspect(engine.sync_engine).get_table_names()\n", True),
        (f"{COUNT}def test_a(engine):\n    assert count(engine) == 1\n", True),
        ("from app.counts import count\ndef test_a(engine):\n    assert count(engine) == 1\n", True),
        ("def test_a(engine):\n    def count():\n        return select(Book)\n    count()\n", True),
        (f"{UNUSED.format('count()')}def test_a(engine):\n    helper(engine)\n", True),
        (
            "@pytest.fixture\ndef db(engine):\n    return engine.connect()\ndef test_a(db): db.scalar(select(Book))\n",
            True,
        ),
        (
            (
                "@pytest.fixture\ndef db(engine):\n    return engine.connect()\n@pytest.fixture\ndef rows(db):\n"
                "    return db\ndef test_a(rows):\n    rows.scalar(select(Book))\n"
            ),
            True,
        ),
        ("def test_a(engine):\n    engine.connect().execute(text('SELECT * FROM books'))\n", True),
        ("def test_a(engine):\n    engine.connect().execute(sqlalchemy.text(f'truncate {TABLE}'))\n", True),
        ("def test_a(engine):\n    engine.connect().exec_driver_sql('insert into books values (1)')\n", True),
        ("def test_a(engine):\n    engine.connect().execute(text(QUERY))\n", True),
        # The requests are not followed to what the application does with them.
        ("def test_a(engine):\n    assert TestClient(app).get('/').status_code == 200\n", True),
        ("def test_a(engine):\n    engine.connect().execute(text('SELECT 1'))\n", False),
        ("def test_a(engine):\n    engine.connect().execute(text('create extension if not exists citext'))\n", False),
        ("def test_a(engine):\n    assert engine.url.database == 'rows from books'\n", False),
        ("def test_a(engine):\n    print('update books', engine)\n    engine.dispose()\n", False),
        ("from app.counts import plain\ndef test_a(engine):\n    assert plain(engine)\n", False),
        ("class Plain: ...\ndef test_a(engine):\n    assert Plain() is not engine\n", False),
        (f"{UNUSED.format('None')}def test_a(engine):\n    helper(engine)\n", False),
        (
            "@pytest.fixture\ndef db(engine):\n    return engine\ndef test_a(db):\n    assert db\ndef test_b(): Book\n",
            False,
        ),
    ],
)
def test_what_shows_that_tables_are_used(tmp_path: Path, test: str, *, is_used: bool) -> None:
    """Without that the engine alone may be right; of a fixture, all count that get it, also through others."""
    names_ = (
        "import sqlalchemy\nfrom fastapi.testclient import TestClient\nfrom kwik import models\n"
        "from kwik.crud import Context, crud_users\nfrom kwik.database import create_session\n"
        "from sqlalchemy import Engine, select, text\nfrom vendor import QUERY, TABLE, app\n"
    )
    counts = (
        f"from sqlalchemy import Engine, select\nfrom app.models import Book\n{COUNT}def plain(e):\n    return e.url\n"
    )
    files = {"src/app/counts.py": counts, TEST_FILE: IMPORTS + names_ + test}
    found = of_tests(convert_files(tmp_path, APP | files))
    assert ("CV083" in found.codes) is is_used


@pytest.mark.parametrize(
    ("conftest", "code"),
    [
        ("session(engine):\n    with rolled_back_session(engine) as s:\n        yield s\n", "CV081"),
        ("user_factory(engine):\n    def _make():\n        return User(engine.url)\n    return _make\n", "CV081"),
        ("regular_user(engine):\n    create_session(engine).add(User())\n", "CV082"),
        # Only others of kwik use it, for a test that asks for one of these.
        ("auth_store(engine):\n    return Store(engine)\n", "CV082"),
    ],
)
def test_an_override_on_the_engine(tmp_path: Path, conftest: str, code: str) -> None:
    """Its one entry says that it has to request the tables too, unless something that it gets has them created."""
    start = "from kwik.database import create_session\nfrom kwik.models import User\nfrom vendor import Store\n"
    test = "def test_a(session, user_factory, client):\n    session.add(Book())\n    client.get('/', user_factory())\n"
    for number, (requested, lacks) in enumerate((("engine", True), ("engine, admin_user", False))):
        fixture = "@pytest.fixture\ndef " + conftest.replace("(engine)", f"({requested})", 1)
        [entry] = converted(tmp_path / str(number), f"{DATABASE}{start}{fixture}", test).entries
        assert entry.code == code
        assert (entry.fix or "").endswith(REQUEST_SCHEMA) is lacks
        assert ("no longer creates the tables" in entry.message) is lacks


def test_an_override_without_an_entry_on_the_engine(tmp_path: Path) -> None:
    """One that is right as it is needs the tables all the same."""
    fixture = (
        "@pytest.fixture\ndef user_factory(engine):\n    async def _make():\n        return Book()\n    return _make\n"
    )
    [entry] = converted(tmp_path, DATABASE + fixture, "def test_a(user_factory): ...\n").entries
    assert (entry.code, entry.fix) == ("CV083", REQUEST_SCHEMA)


def test_the_engine_of_kwik_in_a_fixture_of_kwik_itself(tmp_path: Path) -> None:
    """Its own source is no project that has to request another fixture; its tests are."""
    core = (
        "import pytest\nfrom kwik.models import User\n@pytest.fixture\nasync def engine(): ...\n"
        "@pytest.fixture\nasync def admin_user(engine):\n    return User()\n"
    )
    test = "from kwik.models import User\ndef test_a(engine): User\n"
    files = {"src/kwik/testing/fixtures/core_fixtures.py": core, TEST_FILE: test}
    found = convert_files(tmp_path, files)
    assert [(entry.code, entry.path.name) for entry in found.entries] == [("CV083", "test_m.py")]


def test_the_engine_of_a_test_of_sync_code(tmp_path: Path) -> None:
    """What the entry of the test says leads to the tables as well, so there is no other one."""
    files = {
        "pyproject.toml": '[tool.kwik-migrate]\nkeep_sync = ["app.kept"]\n',
        "src/app/kept.py": KEPT,
        TEST_FILE: (
            "from app.kept import total\nfrom kwik.database import create_session\n"
            "def test_a(engine):\n    total(create_session(engine))\n"
        ),
    }
    [entry] = of_tests(convert_files(tmp_path, APP | files)).entries
    assert (entry.code, entry.fix) == ("CV054", "use `sync_engine` in the place of `engine`")


@pytest.mark.parametrize(
    ("gives", "expected"),
    [("from app.services import add_book\n@pytest.fixture\ndef add():\n    return add_book\n", ["CV011"]), ("", [])],
)
def test_a_name_that_is_not_literal_without_the_fixtures_of_kwik(
    tmp_path: Path, gives: str, expected: list[str]
) -> None:
    """What the fixture may give is then one of the functions that those of the project give, if there are any."""
    conftest = f"{gives}@pytest.fixture\ndef one():\n    return 1\n"
    test = "NAMES = [str()]\n@pytest.mark.parametrize('name', NAMES)\ndef test_a(request, name):\n"
    found = converted(tmp_path, conftest, f"{test}    assert request.getfixturevalue(name)\n")
    assert found.codes == expected


PLAIN = "@pytest.fixture\ndef make_book():\n    def _plain():\n        return Book()\n    return _plain\n"


def test_functions_that_take_the_place_of_each_other(tmp_path: Path) -> None:
    """What one call may lead to becomes a coroutine as a whole, in a fixture that tests of two directories use."""
    root = f"{MADE}@pytest.fixture\ndef shelf(make_book):\n    return make_book()\n"
    deep = {"deep/conftest": PLAIN, "deep/test_d": "def test_d(shelf, make_book):\n    make_book()\n"}
    found = converted(tmp_path, root, "def test_a(shelf):\n    assert shelf\n", **deep)
    assert "async def shelf(make_book):\n    return await make_book()\n" in found.files[CONFTEST]
    assert "    async def _plain():\n        return Book()\n" in found.files["tests/deep/conftest.py"]
    assert "async def test_d(shelf, make_book):\n    await make_book()\n" in found.files["tests/deep/test_d.py"]
    assert found.codes == []


def test_a_helper_for_functions_of_kwik_and_of_the_tests(tmp_path: Path) -> None:
    """Those of kwik are coroutines for certain, so the others have to be."""
    test = "def two(make):\n    return make(), make()\ndef test_a(user_factory, make_book):\n"
    test += "    two(user_factory)\n    two(make_book)\ndef test_b(make_book):\n    make_book()\n"
    found = converted(tmp_path, PLAIN, test)
    assert "    async def _plain():\n" in found.files[CONFTEST]
    assert "async def two(make):\n    return await make(), await make()\n" in found.files[TEST_FILE]
    assert "    await two(make_book)\nasync def test_b(make_book):\n    await make_book()\n" in found.files[TEST_FILE]
    assert found.codes == []


@pytest.mark.parametrize(
    "other",
    [
        # It is of the application, which tests do not change, or what its decorator gives is not known.
        "from app.titles import title\n@pytest.fixture\ndef make_book():\n    return title\n",
        "from vendor import wrap\n" + PLAIN.replace("    def _plain", "    @wrap\n    def _plain"),
        "from unittest.mock import MagicMock\n@pytest.fixture\ndef make_book():\n    return MagicMock()\n",
    ],
)
def test_a_call_that_may_lead_elsewhere(tmp_path: Path, other: str) -> None:
    """It is left and reported, and what it may lead to besides stays as it is."""
    root = f"{MADE}@pytest.fixture\ndef shelf(make_book):\n    return make_book()\n"
    files = {
        "src/app/titles.py": "def title():\n    return 'x'\n",
        CONFTEST: IMPORTS + root,
        "tests/deep/conftest.py": IMPORTS + other,
        "tests/deep/test_d.py": "def test_d(shelf):\n    assert shelf\n",
        TEST_FILE: "def test_a(shelf):\n    assert shelf\n",
    }
    found = convert_files(tmp_path, APP | files)
    assert "\ndef shelf(make_book):\n    return make_book()\n" in found.files[CONFTEST]
    for name in ("src/app/titles.py", "tests/deep/conftest.py", "tests/deep/test_d.py"):
        assert found.files[name] == files[name]
    [entry] = found.entries
    assert (entry.code, entry.fix) == ("CV022", findings.AWAIT_OF_FIXTURE)


@pytest.mark.parametrize(
    "gives",
    [
        "from app.titles import title\n@pytest.fixture\ndef other():\n    return title\n",
        "other = pytest.fixture(dict)\n",
    ],
)
def test_a_helper_for_a_coroutine_of_kwik_and_something_else(tmp_path: Path, gives: str) -> None:
    """One ``await`` is not right for both, so the call is reported."""
    test = (
        "def two(make):\n    return make()\ndef test_a(user_factory, other):\n    two(user_factory)\n    two(other)\n"
    )
    files = {
        "src/app/titles.py": "def title():\n    return 'x'\n",
        CONFTEST: IMPORTS + gives,
        TEST_FILE: IMPORTS + test,
    }
    found = convert_files(tmp_path, APP | files)
    assert {name: found.files[name] for name in files} == files
    [entry] = found.entries
    assert (entry.code, entry.fix) == ("CV022", findings.AWAIT_OF_FIXTURE)
    assert "`tests.test_m.two` uses `user_factory`" in entry.message


def test_a_function_that_no_test_calls(tmp_path: Path) -> None:
    """Only tests can get it from the fixture, so it is written for them like the others."""
    own = (
        "from kwik.database import create_engine, create_session\n@pytest.fixture\ndef own(settings):\n"
        "    return create_session(create_engine(settings))\n"
    )
    make = "@pytest.fixture\ndef make(own):\n    def _make():\n        own.flush()\n    return _make\n"
    found = converted(tmp_path, own + make, "def test_a(make):\n    assert make\n")
    assert "    async def _make():\n        await own.flush()\n" in found.files[CONFTEST]
    assert found.codes == []


# -- tests of code that stays sync -----------------------------------------------------------------------------

KEPT = (
    "from sqlalchemy import Engine\nfrom sqlalchemy.orm import Session\n\n\n"
    "def total(session: Session):\n    return session.scalar(1)\n\n\n"
    "def count(ctx):\n    return ctx.session.scalar(1)\n\n\nclass Reader:\n    def run(self): ...\n\n\n"
    "class Service(Reader):\n"
    "    def __init__(self, session: Session):\n        self.session = session\n\n"
    "    def run(self):\n        return self.session.scalar(1)\n\n\n"
    "class Counted:\n    def __init__(self, session: Session):\n        self.session = session\n"
    "        self.count = self.session.scalar(1)\n\n\n"
    "def outer(session: Session, n=0):\n    def inner(n):\n        def last():\n            return other()\n\n"
    "        return last()\n\n    def other():\n        return session.scalar(n)\n\n    return inner(1)\n\n\n"
    "def checked(f):\n    def inner(session: Session):\n        session.flush()\n        return f(session)\n\n"
    "    return inner\n\n\n@checked\ndef named(session): ...\n\n\n"
    "def main():\n    return total(make())\n\n\ndef make(): ...\n\n\n"
    "async def flushed(session: Session):\n    await session.flush()\n\n\nasync def saved(db):\n    await db.flush()\n"
    "\n\ndef boxed(session: Session):\n    class Box:\n        own = session\n\n        def run(self):\n"
    "            return self.own.scalar(1)\n\n    return Box().run()\n"
    "\n\ndef both(session: Session, engine: Engine):\n    engine.connect()\n    return session.scalar(1)\n"
)
GIVES_SERVICE = "@pytest.fixture\ndef service(session):\n    return Service(session)\n"
GIVES_TOTAL = "@pytest.fixture\ndef get(session):\n    def _get():\n        return total(session)\n    return _get\n"
KEEPS = "STATE = {}\n@pytest.fixture(autouse=True)\ndef keep(session):\n    STATE['db'] = session\n"


OWN_IN_TEST = (
    "from kwik.database import create_engine, create_session\ndef test_a(settings, engine, row):\n"
    "    s = create_session(create_engine(settings))\n"
)
ROW = "@pytest.fixture\ndef row(session):\n    return 1\n"
"""A test that makes its own session next to that of others, and the fixture that it asks for."""


OWN = "give this test a fixture of its own on `sync_session` in the place of {}"
OWN_ENGINE = OWN.replace("sync_session", "sync_engine")
OWN_AND_AWAIT = f"{findings.OWN_FIXTURE.format('sync_session')}, and {findings.AWAIT_COROUTINES}"
USE = "use `sync_session` in the place of `session`"
ENGINE = "and use `sync_engine` in the place of `engine`"


@pytest.mark.parametrize(
    ("conftest", "test", "expected"),
    [
        (
            "",
            "def test_a(session):\n    total(session)\n",
            {"tests.test_m.test_a": USE},
        ),
        # The fixture of kwik has the session as well, and may write through it.
        (
            "",
            "def test_a(admin_context):\n    count(admin_context)\n",
            {"tests.test_m.test_a": findings.THROUGH_ASYNC},
        ),
        (
            GIVES_SERVICE,
            "def test_a(service):\n    service.run()\ndef test_b(service): service.run()\ndef test_c(service): ...\n",
            dict.fromkeys(["tests.test_m.test_a", "tests.test_m.test_b"], OWN.format("`service`")),
        ),
        (GIVES_TOTAL, "def test_a(get):\n    get()\n", {"tests.test_m.test_a": OWN.format("`get`")}),
        (
            f"{GIVES_TOTAL}@pytest.fixture\ndef go(get):\n    return get\n",
            "def test_a(go):\n    go()\n",
            {"tests.test_m.test_a": OWN.format("`go`")},
        ),
        # A fixture that runs without a request gives it through the object of the test, or where it keeps it.
        (
            "",
            (
                "class TestA:\n    @pytest.fixture(autouse=True)\n    def setup(self, session):\n"
                "        self.session = session\n    def test_a(self):\n        self.ask()\n"
                "    def ask(self):\n        return total(self.session)\n"
            ),
            {"tests.test_m.TestA.test_a": OWN.format("`setup`")},
        ),
        (
            PLAIN,
            (
                "class TestA:\n    @pytest.fixture(autouse=True)\n    def setup(self, session, make_book):\n"
                "        self.session, self.make = session, make_book\n    def test_a(self):\n"
                "        total(self.session)\n"
            ),
            {"tests.test_m.TestA.test_a": OWN.format("`setup`")},
        ),
        *(
            (
                (
                    "class Holder:\n    db = None\nSTATE, FOUND = {}, []\n"
                    f"@pytest.fixture(autouse=True)\ndef keep(session, monkeypatch):\n    {keeps}\n"
                ),
                f"from tests.conftest import FOUND, STATE, Holder\ndef test_a():\n    total({kept})\n",
                {"tests.test_m.test_a": OWN.format("`keep`") + doubt},
            )
            for keeps, kept, doubt in (
                ("setattr(Holder, 'db', session)", "Holder.db", findings.IF_NONE),
                ("monkeypatch.setattr(Holder, 'db', session)", "Holder.db", findings.IF_NONE),
                ("STATE.update(db=session)", "STATE['db']", ""),
                ("STATE.update({'db': session})", "STATE['db']", ""),
                ("STATE.setdefault('db', session)", "STATE['db']", ""),
                ("FOUND.append(session)", "FOUND[0]", ""),
            )
        ),
        # This one keeps nothing: what the test gives to sync code comes from elsewhere.
        (
            "@pytest.fixture(autouse=True)\ndef keep(session):\n    session.add(Book())\n",
            "import copy\ndef test_a():\n    total(copy.copy(1))\n",
            {},
        ),
        (
            f"{KEEPS}@pytest.fixture(autouse=True)\ndef other(settings):\n    yield\n",
            "from tests.conftest import STATE\ndef test_a():\n    total(STATE['db'])\n",
            {"tests.test_m.test_a": OWN.format("`keep`")},
        ),
        (
            f"{KEEPS}@pytest.fixture(autouse=True)\ndef other(session):\n    yield\n",
            "from tests.conftest import STATE\ndef test_a():\n    total(STATE['db'])\n",
            {"tests.test_m.test_a": findings.THROUGH_ASYNC},
        ),
        (
            "@pytest.fixture(autouse=True)\ndef other(session):\n    yield\n",
            "import copy\ndef test_a():\n    total(copy.copy(1))\n",
            {},
        ),
        # Other tests give the fixture something else.
        (
            f"from unittest.mock import MagicMock\n{GIVES_SERVICE}",
            (
                "class TestA:\n    @pytest.fixture\n    def session(self):\n        return object()\n"
                "    def test_a(self, service):\n        service.run()\ndef test_b(service): ...\n"
            ),
            {"tests.test_m.TestA.test_a": OWN.format("`service`") + findings.IF_NONE},
        ),
        # What a fixture does itself is wrong for all that use it.
        (
            f"{GIVES_SERVICE}@pytest.fixture\ndef go(service):\n    return lambda: service.run()\n",
            "def test_a(go):\n    assert go\n",
            {"tests.conftest.go": findings.GIVE_SYNC},
        ),
        (
            "@pytest.fixture\ndef rows(session):\n    return total(session)\n",
            "def test_a(rows):\n    assert rows\n",
            {"tests.conftest.rows": findings.GIVE_SYNC},
        ),
        # So it is with a context, which the function that `run_sync` calls cannot make of its session.
        *(
            (
                f"from app.kept import count\nfrom kwik.crud import Context\n@pytest.fixture\n{fixture}",
                "def test_a(rows):\n    assert rows\n",
                {"tests.conftest.rows": f"{findings.GIVE_SYNC}{findings.NO_CONTEXT}"},
            )
            for fixture in (
                "def rows(session):\n    return count(Context(session=session))\n",
                "def rows(admin_context):\n    return count(admin_context)\n",
            )
        ),
        # The name may be that of the session.
        (
            "",
            "def test_a(request):\n    total(request.getfixturevalue(str()))\n",
            {"tests.test_m.test_a": f"{USE}{findings.IF_NONE}"},
        ),
        # A constructor, the wrapper of a decorator and an inner function use it themselves.
        *(
            (
                "",
                f"from app.kept import Counted, boxed, named, outer\ndef test_a(session):\n    {call}\n",
                {"tests.test_m.test_a": USE},
            )
            for call in ("Counted(session)", "named(session)", "outer(session)", "boxed(session)")
        ),
        # The object is of a class that has another method in the place of the one that is called.
        (
            GIVES_SERVICE,
            (
                "from app.kept import Reader\ndef ask(one: Reader):\n    return one.run()\n"
                "def test_a(service):\n    ask(service)\n"
            ),
            {"tests.test_m.test_a": OWN.format("`service`")},
        ),
        # What is kept as it is may be written for an async one.
        (
            "",
            (
                "from app.kept import flushed, saved\nasync def test_a(session):\n    await flushed(session)\n"
                "    await saved(session)\n"
            ),
            {},
        ),
        # Nothing makes this one async: no other code uses it.
        (
            (
                "from kwik.database import create_engine, create_session\n@pytest.fixture\ndef db(settings):\n"
                "    return create_session(create_engine(settings))\n"
            ),
            "def test_a(db):\n    total(db)\n",
            {},
        ),
        # It makes its own session, or the test gives it a sync one.
        ("", "def test_a():\n    main()\n", {}),
        (ROW, f"{OWN_IN_TEST}    s.flush()\n    total(s)\n", {}),
        (ROW, f"{OWN_IN_TEST}    with s:\n        total(s)\n", {}),
        (ROW, f"{OWN_IN_TEST}    def ask():\n        s.flush()\n        return total(s)\n    ask()\n", {}),
        (ROW, f"{OWN_IN_TEST}    Base.metadata.create_all(create_engine(settings))\n    s.flush()\n    total(s)\n", {}),
        (
            "",
            (
                "from kwik.database import create_engine, session_scope\nclass TestA:\n"
                "    def test_a(self, settings):\n        with session_scope(engine=create_engine(settings)) as s:\n"
                "            s.flush()\n            total(s)\n"
            ),
            {},
        ),
        (
            "",
            (
                "import sqlalchemy\nfrom sqlalchemy.orm import Session\ndef test_a():\n"
                "    s = Session(sqlalchemy.create_engine('x'))\n    s.flush()\n    total(s)\n"
            ),
            {},
        ),
        # What it asks for by name is a session, or may be one, or a factory of kwik.
        *(
            ("", f"{OWN_IN_TEST.replace('engine, row', 'request')}    {asked}\n    s.flush()\n    total(s)\n", expected)
            for asked, expected in (
                ("request.getfixturevalue('session')", {"tests.test_m.test_a": USE}),
                ("request.getfixturevalue(str())", {"tests.test_m.test_a": OWN_AND_AWAIT}),
                ("request.getfixturevalue('settings')", {}),
            )
        ),
        # The context of others is one that 2.0 takes.
        ("", f"{OWN_IN_TEST.replace('row', 'admin_context')}    s.flush()\n    total(s)\n", {}),
        # It calls a coroutine besides, which has to be awaited, and which has another session.
        (
            ROW,
            f"{OWN_IN_TEST.replace('row)', 'user_factory)')}    s.flush()\n    total(s)\n    user_factory()\n",
            {"tests.test_m.test_a": OWN_AND_AWAIT},
        ),
        # Its engine is that of the other tests.
        (
            ROW,
            f"{OWN_IN_TEST.replace('create_engine(settings)', 'engine')}    s.flush()\n    total(s)\n",
            {"tests.test_m.test_a": "use `sync_engine` in the place of `engine`"},
        ),
        ("", "def test_a(session):\n    assert session\n    main()\n", {}),
        ("", "def test_a(sync_session):\n    total(sync_session)\n", {}),
        (GIVES_SERVICE.replace("session", "sync_session"), "def test_a(service):\n    service.run()\n", {}),
        (GIVES_TOTAL.replace("session", "sync_session"), "def test_a(get):\n    get()\n", {}),
    ],
)
def test_tests_of_code_that_stays_sync(tmp_path: Path, conftest: str, test: str, expected: dict[str, str]) -> None:
    """Each test that gives an async session to such code is reported once, with what to do, and stays as it is."""
    files = {
        "pyproject.toml": '[tool.kwik-migrate]\nkeep_sync = ["app.kept"]\n',
        "src/app/kept.py": KEPT,
        CONFTEST: f"{IMPORTS}from app.kept import Service, total\n{conftest}",
        TEST_FILE: f"{IMPORTS}from kwik.models import Base\nfrom app.kept import count, main, total\n{test}",
    }
    found = of_tests(convert_files(tmp_path, APP | files))
    assert {entry.message.split("`")[1]: entry.fix for entry in found.entries} == expected
    assert found.codes == ["CV054"] * len(expected)
    assert (found.files[CONFTEST], found.files[TEST_FILE]) == (files[CONFTEST], files[TEST_FILE])


USERS = (
    "from kwik.database import create_engine, create_session\nfrom kwik.testing.fixtures import rolled_back_session\n"
    f"{GIVES_SERVICE}"
    "@pytest.fixture\ndef again(service):\n    return service\n"
    "@pytest.fixture\ndef row(session):\n    return 1\n"
    "@pytest.fixture\ndef deep(row):\n    return 1\n"
    "@pytest.fixture\ndef logged(client):\n    return 1\n"
    "@pytest.fixture\ndef on_engine(engine):\n    return 1\n"
    "@pytest.fixture\ndef own(settings):\n    return create_session(create_engine(settings))\n"
    "@pytest.fixture\ndef make(own):\n    def _make():\n        own.flush()\n    return _make\n"
    "@pytest.fixture\ndef db(session):\n    return session\n"
    "@pytest.fixture\ndef writes(db):\n    return 1\n"
    "@pytest.fixture\ndef served(service):\n    return 1\n"
    "@pytest.fixture\ndef opened(engine):\n    with rolled_back_session(engine) as s:\n        yield s\n"
    "@pytest.fixture\ndef on_opened(opened):\n    return 1\n"
    "@pytest.fixture\ndef bind(engine):\n    return engine\n"
)
"""Fixtures that use the session of kwik, also under another name, or only its engine or a session of their own."""
AS_CASE = (
    "import unittest\nclass TestA(unittest.TestCase):\n    @pytest.fixture(autouse=True)\n    def setup(self, {}):\n"
    "        self.session = session\n    def test_a(self):\n        total(self.session)\n"
)


@pytest.mark.parametrize(
    ("test", "fix"),
    [
        # One function has the session: the test, or the fixture that it comes from.
        ("def test_a(session):\n    total(session)\n", USE),
        ("def test_a(service):\n    service.run()\n", OWN.format("`service`")),
        ("def test_a(again):\n    again.run()\n", OWN.format("`again`")),
        ("def test_a(session, on_engine, regular_user):\n    total(session)\n", USE),
        ("def test_a(db):\n    total(db)\n", OWN.format("`db`")),
        ("def test_a(opened, regular_user):\n    total(opened)\n", OWN.format("`opened`")),
        (
            "@pytest.fixture\ndef session(session):\n    return session\ndef test_a(session):\n    total(session)\n",
            OWN.format("`session`"),
        ),
        (AS_CASE.format("session"), OWN.format("`setup`")),
        ("def test_a(engine, session):\n    session.flush()\n    total(create_session(engine))\n", f"{USE}, {ENGINE}"),
        # Another one may write through it as well, wherever the test gets it from.
        ("def test_a(session, service):\n    total(session)\n", findings.THROUGH_ASYNC),
        ("def test_a(service, row):\n    service.run()\n", findings.THROUGH_ASYNC),
        ("def test_a(session, deep):\n    total(session)\n", findings.THROUGH_ASYNC),
        ("@pytest.mark.usefixtures('row')\ndef test_a(session):\n    total(session)\n", findings.THROUGH_ASYNC),
        (
            "def test_a(session, request):\n    request.getfixturevalue('row')\n    total(session)\n",
            findings.THROUGH_ASYNC,
        ),
        (
            (
                "@pytest.fixture(autouse=True)\ndef always(session):\n    yield\n"
                "def test_a(session):\n    total(session)\n"
            ),
            findings.THROUGH_ASYNC,
        ),
        *(
            (f"def test_a(session, {name}):\n    total(session)\n", findings.THROUGH_ASYNC)
            for name in ("client", "logged", "admin_context", "sibling_session")
        ),
        # So it may when it comes under another name, or is another one that a fixture gives.
        ("def test_a(db, writes):\n    total(db)\n", findings.THROUGH_ASYNC),
        ("@pytest.mark.usefixtures('writes')\ndef test_a(db):\n    total(db)\n", findings.THROUGH_ASYNC),
        ("def test_a(service, served):\n    service.run()\n", findings.THROUGH_ASYNC),
        ("def test_a(opened, on_opened):\n    total(opened)\n", findings.THROUGH_ASYNC),
        ("def test_a(session, make):\n    assert make\n    total(session)\n", findings.THROUGH_ASYNC),
        # What the engine gives is committed: the sync code has an engine of its own, and the test keeps the session.
        (
            "def test_a(engine, session, row):\n    session.flush()\n    total(create_session(engine))\n",
            f"{ENGINE.removeprefix('and ')}, and {findings.AWAIT_COROUTINES}",
        ),
        ("def test_a(session, engine):\n    both(session, engine)\n", f"{USE}, {ENGINE}"),
        (
            "def test_a(session, engine, row):\n    both(session, engine)\n",
            f"{ENGINE.removeprefix('and ')}, and {findings.THROUGH_ASYNC}",
        ),
        # A fixture of the project that gives an engine has to give a sync engine.
        ("def test_a(bind):\n    total(create_session(bind))\n", OWN_ENGINE.format("`bind`")),
        (
            (
                "@pytest.fixture\ndef engine(settings):\n    return create_engine(settings)\n"
                "def test_a(engine):\n    total(create_session(engine))\n"
            ),
            OWN_ENGINE.format("`engine`"),
        ),
        (
            "def test_a(db, bind):\n    both(db, bind)\n",
            f"{OWN.format('`db`')}, and {OWN_ENGINE.format('`bind`')}",
        ),
        # Kwik's context takes no sync session, so one that the test makes needs another object in its place.
        ("def test_a(session):\n    count(Context(session=session))\n", f"{USE}{findings.NO_CONTEXT}"),
        (
            "def test_a(session):\n    def ask():\n        return count(Context(session=session))\n    ask()\n",
            f"{USE}{findings.NO_CONTEXT}",
        ),
        ("def test_a(session, row):\n    count(Context(session=session))\n", findings.THROUGH_ASYNC),
        (AS_CASE.format("session, row"), findings.FIX_UNITTEST),
        # What a coroutine writes may go through the async one, wherever it has its session from.
        ("def test_a(session, make):\n    make()\n    total(session)\n", findings.THROUGH_ASYNC),
    ],
)
def test_who_uses_the_session_that_sync_code_gets(tmp_path: Path, test: str, fix: str) -> None:
    """The sync session has a connection of its own: it is right for a test when nothing else uses the async one."""
    files = {
        "pyproject.toml": '[tool.kwik-migrate]\nkeep_sync = ["app.kept"]\n',
        "src/app/kept.py": KEPT,
        CONFTEST: f"{IMPORTS}from app.kept import Service\n{USERS}",
        TEST_FILE: (
            f"{IMPORTS}from app.kept import both, count, total\nfrom kwik.crud import Context\n"
            f"from kwik.database import create_engine, create_session\n{test}"
        ),
    }
    found = convert_files(tmp_path, APP | files)
    [entry] = [one for one in found.entries if one.code == "CV054"]
    assert entry.fix == fix


@pytest.mark.parametrize(
    ("test", "expected"),
    [
        ("", [("CV054", "test_a")]),
        # The second test gives it a sync session, and has no entry that names the context.
        (
            "def test_b():\n    ask(Session(sqlalchemy.create_engine('x')))\n",
            [("CV027", "ask"), ("CV054", "test_a")],
        ),
    ],
)
def test_a_context_that_a_helper_makes(tmp_path: Path, test: str, expected: list[tuple[str, str]]) -> None:
    """What the entry of a test says of it is enough when no other test leads there."""
    helper = "def ask(db: Session):\n    return count(Context(session=db))\n"
    files = {
        "pyproject.toml": '[tool.kwik-migrate]\nkeep_sync = ["app.kept"]\n',
        "src/app/kept.py": KEPT,
        TEST_FILE: (
            "import sqlalchemy\nfrom app.kept import count\nfrom kwik.crud import Context\n"
            f"from sqlalchemy.orm import Session\n{helper}def test_a(session):\n    ask(session)\n{test}"
        ),
    }
    found = of_tests(convert_files(tmp_path, APP | files))
    assert [(one.code, one.message.split("`")[1].rpartition(".")[2]) for one in found.entries] == expected
    assert found.entries[-1].fix == f"{USE}{findings.NO_CONTEXT}"


@pytest.mark.parametrize("more", ["", "    add(s)\n"])
def test_a_test_on_an_engine_of_the_application(tmp_path: Path, more: str) -> None:
    """What makes its session is given an async engine, and the next run finds that as well."""
    made = "from kwik.database import create_engine, create_session\nfrom sqlalchemy.orm import Session\n"
    files = {
        "pyproject.toml": '[tool.kwik-migrate]\nkeep_sync = ["app.kept"]\nasync_roots = ["app.jobs.go"]\n',
        "src/app/kept.py": KEPT,
        "src/app/jobs.py": (
            f"{made}engine = create_engine('x')\ndef add(session: Session):\n    session.flush()\n"
            "def go():\n    with create_session(engine) as s:\n        add(s)\n"
        ),
        TEST_FILE: (
            f"{made}from app.jobs import add, engine\nfrom app.kept import total\n"
            "def passing(session: Session):\n    return total(session)\ndef test_a():\n"
            f"    s = create_session(engine)\n{more}    passing(s)\n"
        ),
    }
    for _ in range(2):
        found = of_tests(convert_files(tmp_path, APP | files))
        assert [(entry.code, entry.message.split("`")[1]) for entry in found.entries] == [
            ("CV054", "tests.test_m.test_a")
        ]
        files |= found.files


@pytest.mark.parametrize(
    ("test", "is_awaited"),
    [
        ("def test_a(engine, make_book):\n    make_book()\n", True),
        ("def test_a(engine, make_book):\n    [make_book][0]()\n", True),
        ("def test_a(engine, request):\n    request.getfixturevalue(str())()\n", True),
        ("def test_a(engine, made):\n    made()\n", True),
        ("def test_a(engine, make_book):\n    def go():\n        make_book()\n    go()\n", True),
        # What is there gives no coroutine, is awaited already, or comes with the sync session.
        ("def test_a(engine, make_book):\n    assert make_book\n    title()\n", False),
        ("async def test_a(engine, user_factory):\n    await user_factory()\n", False),
        ("def test_a(engine, get):\n    get()\n", False),
    ],
)
def test_what_a_test_that_is_left_calls_besides(tmp_path: Path, test: str, *, is_awaited: bool) -> None:
    """Coroutines of kwik or of a fixture are to be awaited; what they write is on the engine once it is committed."""
    fixtures = (
        f"from vendor import wrap\n{MADE}@pytest.fixture\ndef made(make_book):\n    @wrap\n    def _made():\n"
        "        return make_book()\n    return _made\n@pytest.fixture\ndef get(session):\n    def _get():\n"
        "        session.flush()\n        return total(session)\n    return _get\n"
    )
    files = {
        "pyproject.toml": '[tool.kwik-migrate]\nkeep_sync = ["app.kept"]\n',
        "src/app/kept.py": KEPT,
        "src/app/titles.py": "def title():\n    return 'x'\n",
        CONFTEST: f"{IMPORTS}from app.kept import total\n{fixtures}",
        TEST_FILE: (
            f"{IMPORTS}from app.kept import total\nfrom app.titles import title\n"
            f"from kwik.database import create_session\n{test}    total(create_session(engine))\n"
        ),
    }
    found = convert_files(tmp_path, APP | files)
    [fix] = [str(entry.fix) for entry in found.entries if entry.code == "CV054"]
    assert fix.startswith("use `sync_engine` in the place of `engine`")
    assert fix.endswith(f", and {findings.AWAIT_COROUTINES}") == is_awaited
    assert found.files[TEST_FILE] == files[TEST_FILE]
    # Another conversion says the same, although what the test calls is ``async def`` by then.
    again = convert_files(tmp_path, found.files | {"pyproject.toml": files["pyproject.toml"]})
    assert [str(entry.fix) for entry in again.entries if entry.code == "CV054"] == [fix]


@pytest.mark.parametrize(
    "inner",
    [
        "make_book()",
        "list(map(make_book, 'ab'))",
        "pytest.raises(ValueError, make_book)",
        "add_book(1)",
        "map(add_book, 'ab')",
    ],
)
def test_the_functions_in_a_test_that_is_left(tmp_path: Path, inner: str) -> None:
    """What they do has the one entry of the test."""
    files = {
        "pyproject.toml": '[tool.kwik-migrate]\nkeep_sync = ["app.kept"]\n',
        "src/app/kept.py": KEPT,
        CONFTEST: f"{IMPORTS}{MADE}",
        TEST_FILE: (
            f"{IMPORTS}from app.kept import total\nfrom app.services import add_book\n"
            f"def test_a(session, make_book):\n    def inner():\n        {inner}\n    total(session)\n    inner()\n"
        ),
    }
    write_files(tmp_path, APP | files)
    analysis = analyse_(tmp_path)
    check_invariants(analysis)
    assert [(entry.code, entry.message.split("`")[1]) for entry in analysis.entries] == [
        ("CV054", "tests.test_m.test_a")
    ]


RUN_THERE = {
    "loop": "one = make()\n    asyncio.new_event_loop().run_until_complete(one)",
    "runner": "one = make()\n    with asyncio.Runner() as runner:\n        runner.run(one)",
    "closed": "one = make()\n    one.close()",
    "sent": "one = make()\n    with pytest.raises(StopIteration):\n        one.send(None)",
    "looked_at": "one = make()\n    assert inspect.iscoroutine(one)\n    run(one)",
    "listed": "run([make(), make()])",
    "passed": "run(make())",
    "in_a_list": "run([make][0]())",
}
"""What a test may do with a coroutine that it does not await."""


def test_a_test_that_runs_its_coroutines_itself(tmp_path: Path) -> None:
    """It gets no ``await`` for a function that is ``async def`` already, also when it has a sync session."""
    conftest = "@pytest.fixture\ndef make():\n    async def _make(): ...\n    return _make\n"
    test = "import asyncio\nimport inspect\ndef run(one):\n    asyncio.run(asyncio.wait_for(one, 1))\n"
    test += "".join(f"def test_{name}(sync_session, make):\n    {body}\n" for name, body in RUN_THERE.items())
    found = converted(tmp_path, conftest, test)
    assert (text_of(found, CONFTEST), text_of(found, TEST_FILE), found.codes) == (conftest, test, [])


@pytest.mark.parametrize(
    ("test", "fix"),
    [
        ("def test_a(session, made):\n    made.run()\n", OWN.format("`made`")),
        ("def test_a(pair):\n    total(pair[0].session)\n", OWN.format("`pair`")),
    ],
)
def test_an_object_with_a_session_that_a_fixture_makes(tmp_path: Path, test: str, fix: str) -> None:
    """The fixture is named although it gets no session from another one: a second test makes its own one async."""
    conftest = (
        "from app.kept import Service\nfrom kwik.database import create_engine, create_session\n"
        "@pytest.fixture\ndef made(settings):\n    s = create_session(create_engine(settings))\n    s.flush()\n"
        "    return Service(s)\n@pytest.fixture\ndef pair(made):\n    return made, 1\n"
    )
    files = {
        "pyproject.toml": '[tool.kwik-migrate]\nkeep_sync = ["app.kept"]\n',
        "src/app/kept.py": KEPT,
        CONFTEST: f"{IMPORTS}{conftest}",
        TEST_FILE: f"from app.kept import total\n{test}def test_b(made): ...\n",
    }
    [entry] = of_tests(convert_files(tmp_path, APP | files)).entries
    assert (entry.code, entry.fix) == ("CV054", fix)


def test_the_calls_of_a_test_that_is_left(tmp_path: Path) -> None:
    """None of them is awaited, whatever the graph says they lead to: a request of the client, a factory, a table."""
    body = "    client.get('/')\n    user_factory()\n    make_book()\n    Base.metadata.create_all(engine)\n"
    needs = "client, user_factory, make_book, engine"
    kept = "    makes = [make_book]\n    count(session)\n"
    test = f"def test_a({needs}, session, count):\n{body}{kept}def test_b({needs}):\n{body}"
    files = {
        "pyproject.toml": '[tool.kwik-migrate]\nkeep_sync = ["app.kept"]\n',
        "src/app/kept.py": KEPT,
        CONFTEST: f"{IMPORTS}from app.kept import total\n{MADE}@pytest.fixture\ndef count():\n    return total\n",
        TEST_FILE: f"{IMPORTS}from kwik.models import Base\n{test}",
    }
    graph, symbols = graph_at(tmp_path, APP | files)
    sites = CallGraph.build(symbols).code.calls
    requests = [site.node for site in sites if m.matches(site.node.func, m.Attribute(attr=m.Name("get")))]
    # The tests that come after this pass find that the client is kwik's.
    graph = replace(graph, calls=graph.calls | dict.fromkeys(requests, "kwik.testing.KwikClient.get"))
    config = Config.load(tmp_path)
    analysis = analyse(symbols, roots_of(tmp_path, symbols), config, symbols.manifest, graph)
    check_invariants(analysis)
    assert analysis.to_async >= {"tests.test_m.test_b"}
    assert "tests.test_m.test_a" not in analysis.to_async
    [entry] = analysis.entries
    assert (entry.code, entry.message.split("`")[1]) == ("CV054", "tests.test_m.test_a")
    assert entry.fix == findings.THROUGH_ASYNC
    callers = {site.node: site.caller for site in sites}
    fixtures = analysis.facts.fixtures
    assert {callers[node] for node in (*fixtures.calls, *fixtures.tables)} == {"tests.test_m.test_b"}
    first, second = (one.span.line for one in (symbols.functions[f"tests.test_m.test_{name}"] for name in "ab"))
    lines = [site.line for site in (*analysis.await_sites, *analysis.table_sites) if site.module == "tests.test_m"]
    assert first < second < min(lines)
    assert len(lines) == body.count("\n")
    # Another analysis with more calls leaves the test as well, although nothing shows any more what it gives.
    assert {name: arrival.function for name, arrival in fixtures.left.items()} == {
        "tests.test_m.test_a": "app.kept.total"
    }
    again = replace(fixtures, calls=fixtures.calls | graph.calls)
    assert analyse(symbols, roots_of(tmp_path, symbols), config, symbols.manifest, again) == analysis


# -- what is reported ------------------------------------------------------------------------------------------

AWAITING = "def awaiting(f):\n    @functools.wraps(f)\n    async def outer(*a): return await f(*a)\n    return outer\n"
LOGGED = "def logged(f):\n    @functools.wraps(f)\n    def inner(*args):\n        return f(*args)\n    return inner\n"


@pytest.mark.parametrize(
    ("conftest", "test", "expected"),
    [
        # What calls it from there is not in sight, or does not await it.
        (MADE, "def test_a(make_book):\n    pytest.raises(ValueError, make_book)\n", [("test_a", "CV022")]),
        ("", "def test_a(user_factory):\n    pytest.raises(ValueError, user_factory)\n", [("test_a", "CV022")]),
        (MADE, "def test_a(make_book):\n    for make in (make_book,):\n        make()\n", [("test_a", "CV011")]),
        (MADE, "def test_a(make_book):\n    list(map(make_book, 'ab'))\n", [("test_a", "CV030")]),
        (MADE, "def test_a(make_book):\n    pytest.raises(ValueError, lambda: make_book())\n", [("test_a", "CV022")]),
        (
            (
                f"from types import SimpleNamespace\n{MADE}@pytest.fixture\ndef makers(make_book):\n"
                "    return SimpleNamespace(book=make_book)\n"
            ),
            "def test_a(makers):\n    makers.book()\n",
            [("makers", "CV011")],
        ),
        # The fixture may give something else.
        (
            MADE.replace("    return _make", "    return _make if title else object()").replace(
                "(admin", "(title, admin"
            ),
            "def test_a(make_book):\n    make_book()\n",
            [("test_a", "CV022")],
        ),
        # Neither pytest nor its plugin for coroutines looks through a plain wrapper.
        (
            f"{LOGGED}@pytest.fixture\n@logged\ndef book(admin_context):\n    return {CREATE}\n",
            "def test_a(book):\n    assert book\n",
            [("inner", "CV022")],
        ),
        (
            LOGGED,
            f"from tests.conftest import logged\n@logged\ndef test_a(admin_context):\n    {CREATE}\n",
            [("inner", "CV022")],
        ),
        # A coroutine function on top of it is one that they await.
        (
            LOGGED + AWAITING,
            (
                "from tests.conftest import awaiting, logged\n@awaiting\n@logged\n"
                f"def test_a(admin_context):\n    {CREATE}\n"
            ),
            [],
        ),
        # These only look at it, or are followed.
        (MADE, "def test_a(make_book):\n    assert make_book and callable(make_book)\n", []),
        (
            MADE,
            (
                "class Shelf:\n    def __init__(self, make):\n        self.make = make\n    def fill(self):\n"
                "        self.make()\ndef test_a(make_book):\n    Shelf(make_book).fill()\n"
            ),
            [],
        ),
    ],
)
def test_what_is_reported(tmp_path: Path, conftest: str, test: str, expected: list[tuple[str, str]]) -> None:
    """Nothing is silent about a coroutine that a test does not await, and each place is one finding."""
    write_files(tmp_path, APP | {CONFTEST: IMPORTS + conftest, TEST_FILE: IMPORTS + test})
    analysis = analyse_(tmp_path)
    check_invariants(analysis)
    found = {(item.holder.rpartition(".")[2], item.code) for item in analysis.blocked}
    assert found == set(expected)
    converted(tmp_path / "again", conftest, test)


# -- which fixtures there are ----------------------------------------------------------------------------------

LAYERS = {
    "tests/plugin.py": "import pytest\n@pytest.fixture\ndef book(): ...\n@pytest.fixture\ndef far(): ...\n",
    "tests/conftest.py": (
        "import pytest\npytest_plugins = ['tests.plugin', 'kwik.testing.fixtures']\n"
        "@pytest.fixture\ndef book(session): ...\n@pytest.fixture(autouse=True)\ndef always(book): ...\n"
        "@pytest.fixture\ndef shelf(book): ...\n@pytest.fixture\nasync def engine(settings): ...\n"
        "@pytest.fixture\ndef make(session):\n    def _make() -> int: ...\n    return _make\n"
    ),
    "tests/api/conftest.py": "import pytest\n@pytest.fixture\ndef book(book): ...\n",
    "tests/api/test_api.py": (
        "import pytest\npytestmark = [pytest.mark.usefixtures('far'), pytest.mark.slow]\n"
        "@pytest.mark.usefixtures('shelf', 'make')\nclass TestA:\n    pytestmark = pytest.mark.usefixtures('engine')\n"
        "    @pytest.fixture\n    def book(self, book): ...\n"
        "    @pytest.fixture(autouse=True)\n    def setup(self, client, make):\n        self.client = client\n"
        "        self.make = make\n"
        "    @pytest.mark.usefixtures('settings')\n    def test_a(self, book, tmp_path): ...\n"
        "def test_b(book, session, make, tmp_path): ...\n"
    ),
    "tests/test_top.py": "def test_c(book, client): ...\ndef helper(book): ...\n",
    "tests/test_unittest.py": (
        "import unittest\nclass Books(unittest.TestCase):\n    def test_d(self): ...\n    def helper(self): ...\n"
    ),
}


def graph_at(tmp_path: Path, files: dict[str, str]) -> tuple[FixtureGraph, SymbolIndex]:
    """Return the graph of the fixtures of some files, and their symbols."""
    symbols = project(tmp_path, files)
    return FixtureGraph.build(symbols, Config.load(tmp_path), symbols.manifest), symbols


def test_the_fixture_that_a_request_gets(tmp_path: Path) -> None:
    """The nearest one counts: of the class, the module, a conftest from the inside out, a plugin, then kwik."""
    graph, _ = graph_at(tmp_path, LAYERS)

    def functions(function: str, name: str) -> list[str | None]:
        return [None if one is None else one.function or f"kwik {one.kwik}" for one in graph.filling(function, name)]

    assert functions("tests.test_top.test_c", "book") == ["tests.conftest.book"]
    assert functions("tests.api.test_api.test_b", "book") == ["tests.api.conftest.book"]
    assert functions("tests.api.test_api.TestA.test_a", "book") == ["tests.api.test_api.TestA.book"]
    assert functions("tests.api.test_api.TestA.book", "book") == ["tests.api.conftest.book"]
    assert functions("tests.api.conftest.book", "book") == ["tests.conftest.book"]
    assert functions("tests.test_top.test_c", "far") == ["tests.plugin.far"]
    assert functions("tests.test_top.test_c", "client") == ["kwik client"]
    assert functions("tests.test_top.test_c", "tmp_path") == [None]
    # A fixture gets what the tests that lead to it have: there may be several, and one is that of a single class here.
    assert set(functions("tests.conftest.always", "book")) == {
        "tests.conftest.book",
        "tests.api.conftest.book",
        "tests.api.test_api.TestA.book",
    }
    assert functions("tests.conftest.shelf", "book") == ["tests.api.test_api.TestA.book"]


def test_what_a_test_requests(tmp_path: Path) -> None:
    """What runs by itself comes first, then what the marks name, and the parameters."""
    graph, _ = graph_at(tmp_path, LAYERS)
    inside = ["always", "setup", "settings", "engine", "shelf", "make", "far", "book", "tmp_path"]
    assert graph.requests("tests.api.test_api.TestA.test_a") == inside
    assert graph.requests("tests.api.test_api.test_b") == ["always", "far", "book", "session", "make", "tmp_path"]
    assert graph.requests("tests.test_top.test_c") == ["always", "book", "client"]
    assert graph.requests("tests.conftest.shelf") == ["book"]
    assert graph.requests("tests.test_top.helper") == []
    assert graph.requests("tests.test_unittest.Books.test_d") == ["always"]
    assert graph.requests("tests.test_unittest.Books.helper") == []


def test_what_is_known_of_a_fixture(tmp_path: Path) -> None:
    """Those of kwik come from the table, those of the project from the source."""
    graph, _ = graph_at(tmp_path, LAYERS)
    client = Fixture("client", None, kwik="client", is_async=True, value_type="kwik.testing.KwikClient")
    assert graph.fixtures["client"] == (client,)
    [factory] = graph.fixtures["user_factory"]
    assert (factory.use, factory.value_type, factory.is_async) == ("await_call", "kwik.models.user.User", False)
    assert graph.fixtures["make"] == (Fixture("make", "tests.conftest.make", value_type="builtins.int"),)
    kwik, own = graph.fixtures["engine"]
    assert (kwik.kwik, own.kwik, own.is_async) == ("engine", None, True)
    assert {one.function for one in graph.fixtures["book"]} == {
        "tests.plugin.book",
        "tests.conftest.book",
        "tests.api.conftest.book",
        "tests.api.test_api.TestA.book",
    }


@pytest.mark.parametrize(
    ("body", "expected"),
    [
        ("client.get(1)", "client"),
        ("c = client; c.get(1)", "client"),
        ("(c := client); c.get(1)", "client"),
        ("self.client.get(1)", "client"),
        ("request.getfixturevalue('client').get(1)", "client"),
        ("own.get(1)", "tests.test_m.own"),
        ("c = client if request else own; c.get(1)", "client tests.test_m.own"),
        ("c = client if request else 1; c.get(1)", ""),
        ("c = client; c = 1; c.get(1)", ""),
        ("client.app.get(1)", ""),
        ("(lambda client: client.get(1))(1)", ""),
        ("other.get(1)", "None"),
        ("one.get(1)", "client"),
    ],
)
def test_the_fixture_that_an_expression_gives(tmp_path: Path, body: str, expected: str) -> None:
    """The object of a method is followed to the fixtures it comes from, when it cannot be anything else."""
    in_test, in_helper = ("pass", body) if body.startswith("one.") else (body, "pass")
    source = (
        "import pytest\n@pytest.fixture\ndef own(): ...\n"
        "class TestA:\n    @pytest.fixture(autouse=True)\n    def setup(self, client):\n        self.client = client\n"
        f"    def test_a(self, client, own, other, request):\n        use(client)\n        {in_test}\n"
        f"def use(one):\n    {in_helper}\n"
    )
    graph, symbols = graph_at(tmp_path, {"tests/test_m.py": source})
    calls = CallGraph.build(symbols).code.calls
    [site] = [one for one in calls if m.matches(one.node.func, m.Attribute(attr=m.Name("get")))]
    found = [
        None if one is None else one.kwik or one.function for one in graph.behind(site.node.func.value, site.scope)
    ]
    assert " ".join(map(str, found)) == expected


PASSING = (
    "import pytest\n@pytest.fixture\ndef own(): ...\n"
    "@pytest.fixture\ndef api(client):\n    client.headers.update(x=1)\n    return client\n"
    "@pytest.fixture\ndef logged_in(api, own):\n    yield api\n"
    "@pytest.fixture\ndef either(api, own):\n    return api if own else own\n"
    "@pytest.fixture\ndef wrapped(client):\n    return Wrapped(client)\n"
    "@pytest.fixture\ndef auth(api, own):\n    return api, own\n"
    "@pytest.fixture\ndef nested(auth):\n    yield (auth[0], 1), auth[1]\n"
    "@pytest.fixture\ndef some(auth, own):\n    return auth if own else (own, 1)\n"
    "@pytest.fixture\ndef starred(api, own):\n    return *own, api\n"
    "@pytest.fixture\ndef around(around): ...\n"
    "class TestA:\n    @pytest.fixture(autouse=True)\n    def setup(self, auth):\n"
    "        self.client, self.own = auth\n"
    "    def test_a(self, request, client, api, logged_in, either, wrapped, auth, nested, some, starred, own):\n"
    "        {}\n"
)
"""Fixtures that give what others give, or something with it."""


@pytest.mark.parametrize(
    ("body", "expected"),
    [
        ("api.get(1)", "client"),
        ("logged_in.get(1)", "client"),
        ("either.get(1)", "client tests.test_m.own"),
        ("wrapped.get(1)", "tests.test_m.wrapped"),
        ("request.getfixturevalue('api').get(1)", "client"),
        # A part of a tuple is that part, and the tuple itself is what its fixture gives.
        ("c, o = auth; c.get(1)", "client"),
        ("c, o = auth; o.get(1)", "tests.test_m.own"),
        ("auth[0].get(1)", "client"),
        ("c = auth[1]; c.get(1)", "tests.test_m.own"),
        ("(c, n), o = nested; c.get(1)", "client"),
        ("nested[0][0].get(1)", "client"),
        ("c, o = api, own; c.get(1)", "client"),
        ("self.client.get(1)", "client"),
        ("self.own.get(1)", "tests.test_m.own"),
        ("c = auth[0] if api else auth[1]; c.get(1)", "client tests.test_m.own"),
        ("auth.get(1)", "tests.test_m.auth"),
        # Which part it is, or what its parts are, is not known.
        ("auth[request].get(1)", ""),
        ("auth[2].get(1)", ""),
        ("*c, o = auth; o.get(1)", ""),
        ("c, *o = auth; o.get(1)", ""),
        ("(c, *o), n = nested; o[0].get(1)", ""),
        ("*o, n = nested; o[0][0].get(1)", ""),
        ("c, o = own; c.get(1)", ""),
        ("c, o = wrapped; c.get(1)", ""),
        ("c, o = client; c.get(1)", ""),
        ("starred[0].get(1)", ""),
        ("starred[1].get(1)", ""),
        ("c, o = some; c.get(1)", "tests.test_m.own client"),
        ("c, o = some; o.get(1)", ""),
        ("c = 1; c, o = c; c.get(1)", ""),
        ("for c, o in auth: c.get(1)", ""),
    ],
)
def test_the_fixture_behind_others(tmp_path: Path, body: str, expected: str) -> None:
    """One that only passes on what another gives is followed to that one, also in a tuple that is written out."""
    graph, symbols = graph_at(tmp_path, {"tests/test_m.py": PASSING.format(body)})
    calls = CallGraph.build(symbols).code.calls
    [site] = [one for one in calls if m.matches(one.node.func, m.Attribute(attr=m.Name("get")))]
    found = [one and (one.kwik or one.function) for one in graph.behind(site.node.func.value, site.scope)]
    assert " ".join(map(str, found)) == expected


def test_the_graph_after_the_conversion(convert_tests: Path) -> None:
    """The fixtures are then as they are once the project is converted."""
    analysis = analyse_(convert_tests)
    before, after = analysis.facts.fixtures, graph_of(analysis)
    assert isinstance(before, FixtureGraph)

    def known(graph: FixtureGraph, name: str) -> list[tuple[bool, str]]:
        return [(one.is_async, one.use) for one in graph.fixtures[name] if one.kwik is None]

    assert (known(before, "db_book"), known(after, "db_book")) == ([(False, "value")], [(True, "value")])
    assert (known(before, "make_book"), known(after, "make_book")) == ([(False, "value")], [(False, "await_call")])
    assert (known(before, "engine"), known(after, "engine")) == ([(False, "value")], [(True, "value")])
    assert (known(before, "kwik_app"), known(after, "kwik_app")) == ([(False, "value")], [(False, "value")])
    # ``getfixturevalue`` cannot set the first two up in the event loop.
    assert [after.awaits(after.fixtures[name][-1]) for name in ("db_book", "make_book", "kwik_app")] == [
        True,
        True,
        False,
    ]
    assert [after.awaits(after.fixtures[name][0]) for name in ("user_factory", "settings")] == [True, False]


def test_the_fixtures_of_kwik_that_await(tmp_path: Path) -> None:
    """One that stays sync awaits what it requests: the API table has its type, and not what it is set up with."""
    symbols = project(tmp_path, {"tests/test_m.py": "def test_a(task_runner, admin_context): ...\n"})
    graph = FixtureGraph.build(symbols, Config.load(tmp_path), symbols.manifest)
    [node] = graph.fixtures[names.TASK_RUNNER]
    assert (node.kwik, node.is_async) == (names.TASK_RUNNER, False)
    awaiting = {name for name, (one, *_) in graph.fixtures.items() if graph.awaits(one)}
    of_session = {"admin_context", "no_user_context", "sibling_session", "sync_session", "task_runner"}
    assert awaiting >= {"session", "engine", "client", "user_factory", *of_session}
    assert awaiting.isdisjoint({"settings", "kwik_app", "auth_store", "postgres"})


def test_what_the_fixtures_of_kwik_request() -> None:
    """The table here says what their code does, for those that kwik has."""
    sources = Path(__file__).resolve().parents[4] / "src/kwik"
    testing = sources / "_next/testing" if (sources / "_next/testing").is_dir() else sources / "testing"
    known = Manifest.load().fixtures.keys()
    found = {}
    for path in sorted(testing.rglob("*.py")):
        for node in ast.walk(ast.parse(path.read_text(encoding="utf-8"))):
            is_function = isinstance(node, ast.FunctionDef | ast.AsyncFunctionDef)
            if is_function and any("pytest.fixture" in ast.unparse(one) for one in node.decorator_list):
                found[node.name] = {arg.arg for arg in node.args.args if arg.arg in known and arg.arg[0] != "_"}
    assert {"engine", "session", "admin_context", "user_factory"} <= found.keys()
    public = {name: requested for name, requested in found.items() if not name.startswith("_")}
    assert {name: set(names.KWIK_REQUESTS.get(name, ())) for name in public} == public


def test_a_call_graph_with_more_calls(tmp_path: Path) -> None:
    """What a call is said to lead to replaces what was not proven, and nothing else."""
    source = (
        "class Box:\n    def __enter__(self): ...\n    def __exit__(self, *_): ...\n    def __call__(self): ...\n"
        "def other(): ...\ndef make() -> Box: ...\ndef f(box: Box):\n    with make():\n        box()\n"
    )
    symbols = project(tmp_path, {"src/app/m.py": source})
    graph = CallGraph.build(symbols)
    [make, box] = [site.node for site in graph.code.calls]
    assert [(edge.callee, edge.kind) for edge in graph.edges if edge.node is box] == [
        ("app.m.Box.__call__", "unproven")
    ]
    changed = graph.with_calls({box: "app.m.other"}, {make: ("app.m.f",)}, {"app.m.f": ("app.m.other",)}, symbols)
    assert {(edge.callee, edge.kind) for edge in changed.edges_from("app.m.f")} == {
        ("app.m.other", "call"),
        ("app.m.f", "unproven"),
        ("app.m.make", "call"),
        ("app.m.Box.__enter__", "implicit"),
        ("app.m.Box.__exit__", "implicit"),
    }
    assert changed.overrides == {"app.m.f": ("app.m.other",)}
    assert graph.with_calls({}, {}, {}, symbols) is graph


@pytest.mark.parametrize(
    ("conftest", "test", "codes"),
    [
        # What a fixture gives is followed, but for a method of a session.
        (
            "def one():\n    return partial(crud_users.get, context=None)\n",
            "def test_a(one):\n    one(entity_id=1)\n",
            [],
        ),
        ("def one(session):\n    return partial(session.get, Book)\n", "def test_a(one):\n    one(1)\n", ["CV010"]),
        (
            "def one(request):\n    return partial(request.param.create, obj_in=1, context=None)\n",
            "def test_a(one):\n    one()\n",
            ["CV010"],
        ),
        # An entry for the place that gets one is about that one, and about no other of the same function.
        (
            (
                "def one(request, session):\n    request.addfinalizer(partial(crud_users.get, entity_id=1))\n"
                "    made(partial(crud_users.get, entity_id=2))\n    return 1\n"
            ),
            "def test_a(one): ...\n",
            ["CV030", "CV011"],
        ),
        # The place has an entry for another coroutine.
        (
            "def one(request, session):\n    request.addfinalizer(partial(session.flush, partial(crud_users.get)))\n",
            "def test_a(one): ...\n",
            ["CV010", "CV030"],
        ),
    ],
)
def test_a_partial_in_a_fixture(tmp_path: Path, conftest: str, test: str, codes: list[str]) -> None:
    """It has an entry of its own only where nothing else shows what becomes of the coroutine."""
    start = "from functools import partial\nfrom kwik.crud import crud_users\nfrom vendor import made\n"
    files = {CONFTEST: f"{IMPORTS}{start}@pytest.fixture\n{conftest}", TEST_FILE: IMPORTS + test}
    assert convert_files(tmp_path, APP | files).codes == codes


@pytest.mark.parametrize(
    ("test", "codes"),
    [
        ("def test_a(user_factory):\n    go(user_factory)\n", ["CV011"]),
        ("def test_a(make_book):\n    go(make=make_book)\n", ["CV011"]),
        ("def test_a(make_book):\n    Keeps(make_book).run()\n", ["CV011"]),
        ("async def test_a(user_factory):\n    await waits(user_factory)\n", []),
        ("def test_a(make_book):\n    assert not isinstance(make_book, Keeps)\n", []),
    ],
)
def test_a_function_of_a_fixture_in_the_application(tmp_path: Path, test: str, codes: list[str]) -> None:
    """Code of the application is not read for it: the place that gives it away has an entry, unless it is awaited."""
    source = (
        "def go(make):\n    return make()\nasync def waits(make):\n    return await make()\n"
        "class Keeps:\n    def __init__(self, make):\n        self.make = make\n"
        "    def run(self):\n        return self.make()\n"
    )
    files = {
        "src/app/go.py": source,
        CONFTEST: IMPORTS + MADE,
        TEST_FILE: f"from app.go import Keeps, go, waits\n{test}",
    }
    assert convert_files(tmp_path, APP | files).codes == codes


def test_a_scenario_that_is_built_in_a_chain(tmp_path: Path) -> None:
    """Each method gives the scenario on, so the last call is known, also through a variable."""
    source = """
        from kwik.testing import Scenario
        def test_a(session, admin_user):
            made = Scenario().with_user(name="a").with_role("b").build(session=session, admin_user=admin_user)
            assert made
        def test_b(session):
            scenario = Scenario().with_admin_user(name="a")
            scenario.with_user(name="b")
            scenario.build(session=session)
    """
    found = converted(tmp_path, "", dedent(source).lstrip())
    out = found.files["tests/test_m.py"]
    assert "made = await Scenario().with_user(" in out
    assert "    await scenario.build(session=session)\n" in out
    assert found.entries == []
