"""Tests for sessions that come through a function of the library, a lambda or a parameter that makes them."""

import re
from pathlib import Path

import pytest
from kwik_migrate.convert.analysis import Analysis
from kwik_migrate.convert.findings import ANNOTATE, ANNOTATE_FACTORY

from .conftest import analyse_, check_invariants, project
from .snippets import (
    HEADER,
    ROUTE,
    Project,
    assert_nothing_left,
    blocked,
    codes,
    convert_files,
    converted_sources,
    copy_converted,
    names,
    source_analysis,
    text_at,
)

IMPORTS = (
    "from collections.abc import Callable\nfrom contextlib import (\n"
    "    AbstractContextManager, closing, nullcontext\n)\nfrom dataclasses import dataclass\n"
    "from typing import cast\nfrom kwik import bridge\nfrom sqlalchemy import Engine\n"
    "from sqlalchemy.orm import sessionmaker\nengine = create_engine(1)\n"
)
USED = f"{ROUTE}return create_session(engine).scalar(1)\n"
"""It makes ``engine`` an async one, whatever the code that comes after it does."""


def converted(analysis: Analysis) -> str:
    """Return the new source of the module ``app.m``."""
    [source] = [text for path, text in converted_sources(analysis).items() if path.name == "m.py"]
    return source


# -- what gives back a session that it gets --------------------------------------------------------------------


@pytest.mark.parametrize(
    ("body", "lines"),
    [
        ("s = cast(Session, session)\n    s.commit()\n", ["await s.commit()"]),
        ("cast('Session', session).commit()\n", ["await cast(", ".commit()"]),
        ("s = cast(Session, ctx.state)\n    s.commit()\n", ["await s.commit()"]),
        (
            "with nullcontext(session) as s:\n        s.commit()\n",
            ["    with nullcontext(session)", "await s.commit()"],
        ),
        (
            "with (nullcontext(session) if ctx else create_session(engine)) as s:\n        s.commit()\n",
            ["async with (nullcontext(session) if ctx else create_async_session(engine))", "await s.commit()"],
        ),
        (
            "cm = nullcontext(session) if ctx else create_session(engine)\n    with cm as s:\n        s.commit()\n",
            ["async with cm as s", "await s.commit()"],
        ),
        (
            "with closing(create_session(engine)) as s:\n        s.commit()\n",
            ["    with closing(create_async_session(engine))", "await s.commit()"],
        ),
        ("x, y = session, 1\n    x.commit()\n", ["await x.commit()"]),
    ],
)
def test_what_gives_back_a_session(tmp_path: Path, body: str, lines: list[str]) -> None:
    """A cast, an empty context manager and one that closes the session give the session itself."""
    a = source_analysis(tmp_path, f"{IMPORTS}{ROUTE}{body}")
    assert names(a) == {"route"}
    source = converted(a)
    assert [line for line in lines if line not in source] == []
    assert codes(a) == []


@pytest.mark.parametrize(
    "body",
    ["s = cast(Session, Session(eng))\n    s.commit()\n", "with nullcontext(Session(eng)) as s:\n        s.commit()\n"],
)
def test_what_gives_back_a_sync_session(tmp_path: Path, body: str) -> None:
    """A session that stays sync does so."""
    a = source_analysis(tmp_path, f"{IMPORTS}{ROUTE}{body}")
    assert (a.to_async, a.blocked) == (frozenset(), ())


# -- functions that make a session -----------------------------------------------------------------------------

WRITER = (
    "class Writer:\n    def __init__(self, make: Callable[[], Session]):\n        self._make = make\n"
    "    def write(self):\n        with self._make() as s:\n            s.commit()\n"
)
RECORD = f"@dataclass\nclass Writer:\n    _make: Callable[[], Session]\n{WRITER.partition('= make\n')[2]}"
OPENED = "def opened():\n    return create_session(engine)\n"
WRITES = f"{ROUTE}Writer({{}}).write()\n"


@pytest.mark.parametrize("cls", [WRITER, RECORD, WRITER.replace("[Callable", "['Callable")])
@pytest.mark.parametrize(
    ("given", "before"),
    [
        ("create_session_factory(engine)", ""),
        ("make", "make = create_session_factory(engine)\n"),
        ("opened", OPENED),
        ("lambda: create_session(engine)", ""),
        ("partial(create_session, engine)", ""),
    ],
)
def test_a_parameter_that_makes_sessions(tmp_path: Path, cls: str, given: str, before: str) -> None:
    """What the annotation says that it gives is async, as with a session factory."""
    a = source_analysis(tmp_path, f"{IMPORTS}{before}{cls}{WRITES.format(given)}")
    source = converted(a)
    assert names(a) == {"Writer.write", "route"}
    assert "async with self._make() as s:\n            await s.commit()" in source
    assert "make: Callable[[], AsyncSession]" in source
    assert "create_session(" not in source
    assert codes(a) == []


@pytest.mark.parametrize("given", ["sessionmaker(eng)", "lambda: Session(eng)", "old"])
def test_a_parameter_that_makes_sync_sessions(tmp_path: Path, given: str) -> None:
    """The class is as it was when all that it gets makes a sync session."""
    old = "def old():\n    return Session(eng)\n"
    a = source_analysis(tmp_path, f"{IMPORTS}{old}{WRITER}{USED}{WRITES.format(given).replace('def route', 'def two')}")
    assert names(a) == {"route"}
    assert (blocked(a), a.retyped_functions.keys()) == ([], {"app.m.route", "app.m.two"})


@pytest.mark.parametrize(
    "made",
    [
        "make = lambda: create_session(engine)\n",
        "make = partial(create_session, engine)\n",
        "make = partial(create_session, bind=engine)\n",
        "MAKERS = {'a': lambda: create_session(engine)}\nmake = MAKERS['a']\n",
    ],
)
def test_a_variable_that_makes_sessions(tmp_path: Path, made: str) -> None:
    """Its factory is rewritten, and what it gives is entered and awaited."""
    a = source_analysis(tmp_path, f"{IMPORTS}{made}{ROUTE}with make() as s:\n        s.commit()\n")
    source = converted(a)
    assert "async with make() as s:\n        await s.commit()" in source
    assert "create_async_session" in source
    assert "create_session(" not in source
    assert "partial(create_session," not in source
    assert codes(a) == []


def test_a_variable_with_an_async_factory(tmp_path: Path) -> None:
    """The session of ``partial`` is async when its factory is."""
    made = "from kwik.database import create_async_session\nmake = partial(create_async_session, engine)\n"
    a = source_analysis(tmp_path, f"{IMPORTS}{made}{ROUTE}with make() as s:\n        s.commit()\n")
    assert "async with make() as s:\n        await s.commit()" in converted(a)


STORE = (
    "local = create_session_factory(engine)\nclass Store:\n    def __init__(self, made):\n        self.made = made\n"
    "    def add(self):\n        {}\n"
)


@pytest.mark.parametrize(
    ("body", "line", "fix"),
    [
        ("with self.made() as s:\n            s.add(1)", "self.made()", ANNOTATE_FACTORY),
        ("with self.made() as s, s.begin():\n            s.add(1)", "self.made()", ANNOTATE_FACTORY),
        ("s = self.made()\n        s.add(1)\n        s.commit()", "s.commit()", ANNOTATE),
    ],
)
@pytest.mark.parametrize("use", ["Store(local).add()", "store.add()"])
def test_an_attribute_that_makes_sessions(tmp_path: Path, body: str, line: str, fix: str, use: str) -> None:
    """Only the call that makes the object shows it, which has its entry; with a type, the conversion does the rest."""
    source = (
        f"{IMPORTS}{STORE.format(body)}store = Store(local)\n{ROUTE}{use}\n    return create_session(engine).scalar(1)"
    )
    a = source_analysis(tmp_path / "first", source)
    assert blocked(a)[0] == (line, "CV022")
    assert a.blocked[0].fix == fix
    a = source_analysis(tmp_path / "typed", source.replace("(self, made)", "(self, made: sessionmaker)"))
    assert (blocked(a), names(a)) == ([], {"route", "Store.add"})


KEEPS_LATER = "self.made = made\n    def opened(self):\n        self.s = self.made(){}\n        return self.s"


@pytest.mark.parametrize(
    ("holder", "use", "code"),
    [("self.s = made(){}", "Holder(made).s", "CV030"), (KEEPS_LATER, "Holder(made).opened()", "CV022")],
)
def test_a_plain_function_that_keeps_an_async_session(tmp_path: Path, holder: str, use: str, code: str) -> None:
    """To call its factory needs no ``await``, also where no type shows that it is async; to use the session does."""
    source = (
        "from fastapi import APIRouter\nfrom kwik.database import create_async_engine, create_async_session_factory\n"
        "router = APIRouter()\nmade = create_async_session_factory(create_async_engine(1))\n"
        f"class Holder:\n    def __init__(self, made):\n        {holder}\n"
        f"@router.get('/')\nasync def route():\n    s = {use}\n    await s.scalar(1)\n"
    )
    right = source.format("")
    result = convert_files(tmp_path / "right", {"src/app/m.py": right})
    assert (result.entries, result.files["src/app/m.py"]) == ([], right)
    result = convert_files(tmp_path / "wrong", {"src/app/m.py": source.format("\n        self.s.flush()")})
    [entry] = result.entries
    assert (entry.code, "uses `AsyncSession.flush`" in entry.message) == (code, True)


def test_a_constructor_that_keeps_a_session(tmp_path: Path) -> None:
    """The factory that it gets becomes async, and with it what the methods of the object use."""
    holder = "class Holder:\n    def __init__(self, made: sessionmaker):\n        self.s = made()\n"
    more = f"{holder}    def count(self):\n        return self.s.scalar(1)\nmade = create_session_factory(engine)\n"
    a = source_analysis(tmp_path, f"{IMPORTS}{more}{ROUTE}return Holder(made).count()\n")
    assert (blocked(a), names(a)) == ([], {"route", "Holder.count"})
    assert "made: async_sessionmaker):\n        self.s = made()\n" in converted(a)


def test_a_namespace_of_a_test_that_makes_sessions(tmp_path: Path) -> None:
    """The code is in one function, or behind a fixture, so what it makes is certain."""
    made = "from types import SimpleNamespace\nimport pytest\nfrom kwik.database import create_session_factory\n"
    made += "@pytest.fixture\ndef db(engine):\n    return SimpleNamespace(make=create_session_factory(engine))\n"
    use = "    with db.make() as own:\n        own.commit()\n"
    own = f"def test_own(engine):\n    db = SimpleNamespace(make=create_session_factory(engine))\n{use}"
    result = convert_files(tmp_path, {"tests/test_m.py": f"{made}def test_db(db):\n{use}{own}"})
    use = "    async with db.make() as own:\n        await own.commit()\n"
    own = f"async def test_own(engine):\n    db = SimpleNamespace(make=create_async_session_factory(engine))\n{use}"
    assert result.files["tests/test_m.py"].endswith(f"async def test_db(db):\n{use}{own}")
    assert result.entries == []


@pytest.mark.parametrize(
    ("factory", "target"),
    [("create_session_factory", "create_session_factory"), ("Session", "Session"), ("sessionmaker", "sessionmaker")],
)
def test_partial_with_a_factory_that_is_not_followed(tmp_path: Path, factory: str, target: str) -> None:
    """It would make a sync object of an engine that is async: one finding where it is made."""
    a = source_analysis(tmp_path, f"{IMPORTS}{USED}make = partial({factory}, engine)\n")
    [item] = a.blocked
    assert (item.code, item.target, item.holder, item.cause) == ("CV030", target, "app.m", None)


# -- context managers and the bridge ---------------------------------------------------------------------------


@pytest.mark.parametrize("annotation", ["AbstractContextManager[Session]", "'AbstractContextManager[Session]'"])
def test_a_session_that_is_annotated_as_a_context_manager(tmp_path: Path, annotation: str) -> None:
    """It is entered as an async one, since that is what the function gives."""
    work = f"def work() -> {annotation}:\n    return create_session(engine)\n"
    a = source_analysis(tmp_path, f"{IMPORTS}{work}{ROUTE}with work() as s:\n        s.commit()\n")
    assert "async with work() as s:\n        await s.commit()" in converted(a)


@pytest.mark.parametrize(
    "body",
    [
        "s: Session = bridge.session()\n    s.flush()\n",
        "s = bridge.session()\n    s.flush()\n",
        "with bridge.session() as s:\n        s.flush()\n",
    ],
)
def test_the_session_of_the_bridge(tmp_path: Path, body: str) -> None:
    """It is the sync view of a session, in whatever code asks for it."""
    a = source_analysis(tmp_path, f"{IMPORTS}{ROUTE}{body}    return session.scalar(1)\n")
    source = converted(a)
    assert body in source
    assert codes(a) == []


# -- sync objects that a helper needs --------------------------------------------------------------------------

BASE = "from sqlalchemy.orm import DeclarativeBase\nclass Base(DeclarativeBase): ...\nclass Book(Base): ...\n"
GOES = "create_session(engine).scalar(1)\n"


@pytest.mark.parametrize(
    ("helper", "use", "line"),
    [
        ("def reset(e: Engine):\n    Base.metadata.create_all(e)\n", "reset(engine)", "Base.metadata.create_all(e)"),
        ("def reset(e):\n    Base.metadata.drop_all(bind=e)\n", "reset(engine)", "Base.metadata.drop_all(bind=e)"),
        ("def reset(e):\n    Book.__table__.create(e)\n", "reset(engine)", "Book.__table__.create(e)"),
        (
            "books = sqlalchemy.Table('b', Base.metadata)\ndef reset(e):\n    books.drop(e)\n",
            "reset(engine)",
            "books.drop(e)",
        ),
        ("def reset(e: Engine):\n    return sqlalchemy.inspect(e)\n", "reset(engine)", "sqlalchemy.inspect(e)"),
        ("def reset(e: Engine):\n    return Session(e)\n", "reset(engine)", "Session(e)"),
        ("def reset(e):\n    return sessionmaker(bind=e)\n", "reset(engine)", "sessionmaker(bind=e)"),
        (
            (
                "class Db:\n    def __init__(self, e):\n        self.e = e\n    def reset(self):\n"
                "        Base.metadata.create_all(self.e)\n"
            ),
            "Db(engine).reset()",
            "Base.metadata.create_all(self.e)",
        ),
        (
            "def inner(e):\n    Base.metadata.create_all(e)\ndef reset(e):\n    inner(e)\n",
            "reset(engine)",
            "Base.metadata.create_all(e)",
        ),
        (
            "def reset(e):\n    made.submit(Base.metadata.create_all, e)\n",
            "reset(engine)",
            "made.submit(Base.metadata.create_all, e)",
        ),
    ],
)
@pytest.mark.parametrize("place", ["function", "module"])
def test_a_helper_that_needs_a_sync_object(tmp_path: Path, helper: str, use: str, line: str, place: str) -> None:
    """Its caller shows what it gets; the finding is where the object is used."""
    used = f"{ROUTE}{use}\n    {GOES}" if place == "function" else f"{use}\n{USED}"
    a = source_analysis(tmp_path, f"{IMPORTS}{BASE}{helper}{used}")
    assert blocked(a) == [(line, "CV030")]
    assert a.blocked[0].fix is not None


@pytest.mark.parametrize("use", ["reset(engine)", "Base.metadata.create_all(engine)", "partial(sessionmaker, engine)"])
def test_what_needs_a_sync_object_in_the_next_run(tmp_path: Path, use: str) -> None:
    """The engine of the module is async before that run, and the finding is the same."""
    helper = "def reset(e):\n    Base.metadata.create_all(e)\n"
    a = source_analysis(tmp_path, f"{IMPORTS}{BASE}{helper}{use}\n{USED}")
    again = analyse_(copy_converted(a, tmp_path / "again"))
    assert blocked(again) == blocked(a)
    assert [code for _, code in blocked(a)] == ["CV030"]


def test_a_factory_that_gets_an_async_engine_in_the_next_run(tmp_path: Path) -> None:
    """The function that has the call stays sync, and so does the factory, so the finding stays too."""
    a = source_analysis(tmp_path, f"{IMPORTS}{USED}def script():\n    wrap(create_session(engine))\n")
    again = analyse_(copy_converted(a, tmp_path / "again"))
    assert blocked(again) == blocked(a) == [("create_session(engine)", "CV022")]


@pytest.mark.parametrize("use", ["reset(eng)", "reset(Session(eng))"])
def test_a_helper_that_gets_a_sync_object(tmp_path: Path, use: str) -> None:
    """What it needs is what it has."""
    helper = "def reset(e):\n    Base.metadata.create_all(e)\n"
    a = source_analysis(tmp_path, f"{IMPORTS}{BASE}{helper}{ROUTE}{use}\n    {GOES}")
    assert blocked(a) == []


@pytest.mark.parametrize(
    "given",
    ["session.get_bind()", "session.bind", "session.connection()", "bind"],
)
def test_the_engine_of_a_session(tmp_path: Path, given: str) -> None:
    """An async session has none that a call can use outside ``run_sync``."""
    body = f"bind = session.get_bind()\n    Base.metadata.create_all({given})\n    session.scalar(1)\n"
    a = source_analysis(tmp_path, f"{IMPORTS}{BASE}{ROUTE}{body}")
    assert (f"Base.metadata.create_all({given})", "CV030") in blocked(a)
    assert "route" in names(a)


@pytest.mark.parametrize("method", ["connect", "begin"])
def test_a_connection_of_the_engine_of_a_session(tmp_path: Path, method: str) -> None:
    """The sync engine of an async session connects only inside ``run_sync``."""
    body = f"with session.get_bind().{method}() as c:\n        c.execute(1)\n    session.scalar(1)\n"
    a = source_analysis(tmp_path, f"{ROUTE}{body}")
    assert blocked(a) == [(f"session.get_bind().{method}()", "CV030")]


def test_a_method_with_the_name_of_one_of_sqlalchemy(tmp_path: Path) -> None:
    """A method of the project may take any engine."""
    cls = "class Books:\n    def create(self, e): ...\n    def create_all(self, e): ...\n"
    body = f"Books().create(engine)\n    Books().create_all(engine)\n    {GOES}"
    assert blocked(source_analysis(tmp_path, f"{IMPORTS}{cls}{ROUTE}{body}")) == []


@pytest.mark.parametrize("typed", ["", ": Session"])
def test_a_transaction_that_a_helper_begins(tmp_path: Path, typed: str) -> None:
    """It is begun by the ``await`` alone, in a statement as well."""
    a = source_analysis(
        tmp_path, f"def go(db{typed}):\n    db.begin_nested()\n{ROUTE}go(session)\n    session.flush()\n"
    )
    assert blocked(a) == ([] if typed else [("db.begin_nested()", "CV022")])


# -- factories that get engines of both kinds ------------------------------------------------------------------

MAKE = "def make(e: Engine) -> Session:\n    return create_session(e)\n"
ENTERS = "with {} as s:\n        return s.scalar(1)\n"
SCRIPT = "def script():\n    "


@pytest.mark.parametrize(
    ("make", "call", "shown"),
    [
        (MAKE, "make({})", "make(eng)"),
        ("def make(e):\n    return create_session(e)\n", "make({})", "make(eng)"),
        ("def make(e: Engine) -> list[Session]:\n    return [create_session(e)]\n", "make({})[0]", "make(eng)"),
        ("def make(e: Engine):\n    return {'a': create_session(e)}\n", "make({})['a']", "make(eng)"),
        (
            f"{MAKE.replace('make', 'inner')}def make(e: Engine) -> Session:\n    return inner(e)\n",
            "make({})",
            "make(eng)",
        ),
        (
            (
                "class Db:\n    def __init__(self, e: Engine):\n        self.e = e\n"
                "    def make(self):\n        return create_session(self.e)\n"
            ),
            "Db({}).make()",
            "Db(eng).make()",
        ),
        ("def make(e: Engine):\n    return create_session_factory(e)\n", "make({})()", "make(eng)"),
        (
            "def make(e: Engine, n=1) -> Session:\n    return make(e, 0) if n else create_session(e)\n",
            "make({})",
            "make(eng)",
        ),
    ],
)
@pytest.mark.parametrize("is_async_anyway", [False, True])
def test_a_factory_that_gets_engines_of_both_kinds(
    tmp_path: Path, make: str, call: str, shown: str, *, is_async_anyway: bool
) -> None:
    """It stays, and one finding names what gives it a sync engine and what needs an async session of it."""
    code = f"{make}{ROUTE}{ENTERS.format(call.format('engine'))}{SCRIPT}{ENTERS.format(call.format('eng'))}"
    more = USED.replace("def route", "def used") if is_async_anyway else ""
    a = source_analysis(tmp_path, f"{IMPORTS}{code}{more}")
    [entry] = a.entries
    assert entry.code == "CV020"
    assert f"`{shown}` in `app.m.script`" in entry.message
    assert "`app.m.route` needs an async one" in entry.message
    assert names(a) == ({"used"} if is_async_anyway else set())
    [again] = analyse_(copy_converted(a, tmp_path / "again")).entries
    assert re.sub(r"line \d+", "", again.message) == re.sub(r"line \d+", "", entry.message)


@pytest.mark.parametrize(
    ("source", "code"),
    [
        (
            (
                "class Db:\n    def __init__(self, e: Engine):\n        self.new = create_session_factory(e)\n"
                f"    def make(self):\n        return self.new()\ndb = Db(engine)\n{ROUTE}db.make().commit()\n"
            ),
            "CV030",
        ),
        (
            (
                "def factory_for(e: Engine):\n    return create_session_factory(e)\n"
                f"Local = factory_for(engine)\nOld = factory_for(eng)\n{ROUTE}Local().commit()\n"
            ),
            "CV020",
        ),
    ],
)
def test_a_module_that_makes_the_object_of_a_factory_that_stays(tmp_path: Path, source: str, code: str) -> None:
    """The one entry is where the factory is called, and not where the module gives it the engine."""
    more = USED.replace("def route", "def used")
    a = source_analysis(tmp_path, f"{IMPORTS}{source}{more}")
    causes = [item for item in a.blocked if item.cause is None]
    assert [(text_at(a, item.site), item.code) for item in causes] == [("create_session_factory(e)", code)]


def test_the_engine_that_a_factory_is_called_with(tmp_path: Path) -> None:
    """What makes the session needs an async one, although nothing else in the code says so."""
    source = f"def go(new: Callable[[Engine], Session]):\n    new(engine).commit()\n{ROUTE}go(ctx.state.new)\n"
    a = source_analysis(tmp_path, f"{IMPORTS}{source}")
    assert "engine = create_async_engine(1)" in converted(a)
    assert "await new(engine).commit()" in converted(a)


CALLS_BACK = "Local = create_session_factory(engine)\ndef opened():\n    return Local()\n"


@pytest.mark.parametrize(
    "helper",
    [
        "def retry(fn):\n    return fn()\n",
        "def retry(fn):\n    result = fn()\n    return result\n",
        "def retry(fn):\n    try:\n        return fn()\n    except OSError:\n        return fn()\n",
    ],
)
def test_a_helper_that_gives_what_it_calls(tmp_path: Path, helper: str) -> None:
    """It has nothing to await itself: the session is used where it goes."""
    source = f"{CALLS_BACK}{helper}{ROUTE}s = retry(opened)\n    s.commit()\n"
    a = source_analysis(tmp_path, f"{IMPORTS}{source}")
    assert names(a) == {"route"}
    assert "await s.commit()" in converted(a)
    assert blocked(a) == []


def test_a_helper_that_gives_a_session_to_sync_code(tmp_path: Path) -> None:
    """That code is reported, although no async code uses the helper."""
    helper = "def retry(fn):\n    return fn()\n"
    script = "def script():\n    with retry(opened) as s:\n        s.commit()\n"
    a = source_analysis(tmp_path, f"{IMPORTS}{CALLS_BACK}{helper}{script}{ROUTE}opened().commit()\n")
    assert names(a) == {"route"}
    assert blocked(a) == [("retry(opened)", "CV022"), ("s.commit()", "CV022")]


def test_a_helper_that_code_on_both_sides_uses(tmp_path: Path) -> None:
    """It gives each of them what that one gives it."""
    helper = "def retry(fn):\n    return fn()\n"
    kept = "from app.m import retry\ndef script():\n    retry(lambda: Session(eng)).commit()\n"
    a = source_analysis(tmp_path, f"{IMPORTS}{CALLS_BACK}{helper}{ROUTE}retry(opened).commit()\n", kept=kept)
    assert "await retry(opened).commit()" in converted(a)
    assert blocked(a) == []


def test_a_helper_that_fills_a_list(tmp_path: Path) -> None:
    """What it adds to the variable that it gives back is what it makes."""
    helper = "def several():\n    made = []\n    made.append(create_session(engine))\n    return made\n"
    a = source_analysis(tmp_path, f"{IMPORTS}{helper}{ROUTE}several()[0].commit()\n")
    assert "made.append(create_async_session(engine))" in converted(a)
    assert blocked(a) == []


def test_a_helper_that_uses_what_it_calls(tmp_path: Path) -> None:
    """The session is one that it would have to await."""
    helper = "def retry(fn):\n    result = fn()\n    result.flush()\n    return result\n"
    a = source_analysis(tmp_path, f"{IMPORTS}{CALLS_BACK}{helper}{ROUTE}s = retry(opened)\n    s.commit()\n")
    assert ("result.flush()", "CV022") in blocked(a)


def test_a_module_that_gives_a_factory_a_sync_engine(tmp_path: Path) -> None:
    """Code outside functions counts too."""
    a = source_analysis(tmp_path, f"{IMPORTS}{MAKE}{ROUTE}{ENTERS.format('make(engine)')}OLD = make(eng)\n")
    [entry] = a.entries
    assert (entry.code, names(a)) == ("CV020", set())
    assert "`app.m`" in entry.message


@pytest.mark.parametrize("given", ["engine", "create_engine(2)"])
def test_a_factory_that_gets_two_engines(tmp_path: Path, given: str) -> None:
    """Both become async, and so does what it makes."""
    two = ROUTE.replace("def route", "def two")
    code = f"{MAKE}{ROUTE}{ENTERS.format('make(engine)')}{two}{ENTERS.format(f'make({given})')}"
    a = source_analysis(tmp_path, f"{IMPORTS}{code}")
    assert codes(a) == []
    assert "return create_async_session(e)" in converted(a)


def test_a_test_that_gives_a_factory_a_sync_engine(tmp_path: Path) -> None:
    """The application is converted, and the test has to give it an async one."""
    files = {
        "src/app/m.py": f"{HEADER}{IMPORTS}{MAKE}{ROUTE}{ENTERS.format('make(engine)')}",
        "tests/test_m.py": "from app.m import eng, make\ndef test_make():\n    assert make(eng).scalar(1) == 1\n",
    }
    a = analyse_(tmp_path, project(tmp_path, files))
    check_invariants(a)
    assert names(a) == {"route"}
    assert a.sync_tests == {"tests.test_m.test_make": ("app.m.make",)}
    assert_nothing_left(a)


# -- factories in a table that functions fill --------------------------------------------------------------------

ENGINE_FOR = "def engine_for(kind):\n    if kind not in ENGINES:\n        ENGINES[kind] = create_engine(kind)\n"
IN_ENGINES = f"{ROUTE}with create_session(engine_for('a')) as s:\n        return s.scalar(1)\n"


@pytest.mark.parametrize(
    "source",
    [
        f"ENGINES = {{}}\n{ENGINE_FOR}    return ENGINES[kind]\n{IN_ENGINES}",
        f"ENGINES: dict[str, Engine] = {{}}\n{ENGINE_FOR}    return ENGINES[kind]\n{IN_ENGINES}",
        f"ENGINES = {{}}\n{ENGINE_FOR}    return ENGINES.get(kind)\n{IN_ENGINES}",
        f"ENGINES = dict()\n{ENGINE_FOR}    return ENGINES[kind]\n{IN_ENGINES}",
        f"ENGINES = {{}}\ndef engine_for(kind):\n    return ENGINES.setdefault(kind, create_engine(2))\n{IN_ENGINES}",
        f"ENGINES = {{}}\nENGINES[1] = create_engine(2)\ndef engine_for(kind):\n    return ENGINES[1]\n{IN_ENGINES}",
        (
            "ENGINES = []\ndef engine_for(kind):\n    ENGINES.append(create_engine(2))\n    return ENGINES[0]\n"
            f"{IN_ENGINES}"
        ),
        f"ENGINES = {{}}\n{ENGINE_FOR.replace('[kind]', '[kind, 1]')}    return ENGINES[kind, 1]\n{IN_ENGINES}",
        (
            "ENGINES = []\ndef made_all():\n    yield create_engine(2)\nENGINES.extend(made_all())\n"
            f"def engine_for(kind):\n    return ENGINES[0]\n{IN_ENGINES}"
        ),
        # what else is in the table does not matter
        f"ENGINES = {{}}\n{ENGINE_FOR}    return ENGINES[kind]\nENGINES['n'] = made()\n{IN_ENGINES}",
        f"ENGINES = {{}}\n{ENGINE_FOR}    return ENGINES[kind]\nENGINES['b'] = engine_for('b')\n{IN_ENGINES}",
    ],
)
def test_the_engines_that_a_module_keeps(tmp_path: Path, source: str) -> None:
    """Each of them becomes async, wherever the code is that adds it."""
    a = source_analysis(tmp_path, f"{IMPORTS}{source}")
    changed = converted(a).partition("engine = create_engine(1)\n")[2]  # nothing uses that one
    assert "async with create_async_session(engine_for('a')) as s:\n        return await s.scalar(1)" in changed
    assert "create_engine(" not in changed
    assert codes(a) == []


@pytest.mark.parametrize("made", ["create_session_factory(engine)", "create_session_factory(create_engine(2))"])
def test_the_session_factories_that_a_module_keeps(tmp_path: Path, made: str) -> None:
    """The sessions that they make are entered and awaited."""
    source = f"MADE = {{}}\ndef factory_for(kind):\n    return MADE.setdefault(kind, {made})\n"
    a = source_analysis(tmp_path, f"{IMPORTS}{source}{ROUTE}with factory_for('a')() as s:\n        s.commit()\n")
    changed = converted(a)
    assert "async with factory_for('a')() as s:\n        await s.commit()" in changed
    assert "setdefault(kind, create_async_session_factory(" in changed
    assert codes(a) == []


@pytest.mark.parametrize("made", ["ENGINES['a'] = create_engine(2)", "ENGINES.update({'a': create_engine(2)})"])
def test_a_function_that_only_fills_the_table(tmp_path: Path, made: str) -> None:
    """The entry is the one of a function that makes the engine for a ``global`` variable, also in another module."""
    source = f"ENGINES = {{}}\ndef engine_for(kind):\n    return ENGINES[kind]\n{IN_ENGINES}"
    fill = f"from app.m import ENGINES\ndef fill():\n    {made}\n"
    a = source_analysis(tmp_path, f"{IMPORTS}{source}", other=fill)
    [entry] = a.entries
    assert (entry.code, entry.path.name) == ("CV022", "other.py")
    assert "`kwik.database.create_engine`" in entry.message


@pytest.mark.parametrize(
    ("added", "is_converted"),
    [
        ("ENGINES['old'] = eng", False),
        ("from app.m import ENGINES as all_\n    all_['old'] = eng", False),
        ("ENGINES = {}\n    ENGINES['old'] = eng", True),
    ],
)
def test_a_table_with_a_sync_engine(tmp_path: Path, added: str, *, is_converted: bool) -> None:
    """The route may get that one, so all stays as it was; a variable of the function is another table."""
    source = f"ENGINES = {{}}\n{ENGINE_FOR}    return ENGINES[kind]\ndef other():\n    {added}\n{IN_ENGINES}"
    a = source_analysis(tmp_path, f"{IMPORTS}{source}")
    assert ("route" in names(a), blocked(a)) == (is_converted, [])


FILLED = "TABLE['engine'] = create_engine(2)\nTABLE['cache'] = made()\nTABLE['n'] = None\n"
WITH_ENGINE = "\n    with create_session(TABLE['engine']) as s:\n        s.commit()\n"


@pytest.mark.parametrize(
    ("filled", "use"),
    [
        (f"TABLE = {{}}\n{FILLED}", "TABLE['cache'].scalar(1)"),
        (f"TABLE = {{}}\n{FILLED}", "TABLE.get('cache').close()"),
        (f"TABLE = {{'n': 1}}\n{FILLED}", "TABLE['cache'].close()"),
        ("TABLE = {'engine': create_engine(2), 'cache': made()}\n", "TABLE['cache'].close()"),
        ("TABLE = {}\nTABLE.update({'engine': create_engine(2), 'cache': made()})\n", "TABLE['cache'].close()"),
        ("TABLE = {}\nTABLE.update(engine=create_engine(2), cache=made())\n", "TABLE['cache'].close()"),
        (
            "TABLE = {}\nTABLE['cache'] = made()\nTABLE.setdefault('engine', create_engine(2))\n",
            "TABLE['cache'].close()",
        ),
        # Of these, it is not known which item a key has.
        (f"TABLE = {{}}\n{FILLED}", "TABLE[ctx.key].scalar(1)"),
        (f"TABLE = {{}}\n{FILLED}", "(TABLE[ctx.key] or made()).close()"),
        (f"TABLE = {{}}\n{FILLED}", "for one in TABLE.values():\n        one.close()"),
        (f"TABLE = {{}}\ndef put(key):\n    TABLE[key] = made()\n{FILLED}", "TABLE['cache'].scalar(1)"),
        (f"TABLE = {{}}\n{FILLED}TABLE.update(made())\n", "TABLE['cache'].scalar(1)"),
        (f"TABLE = {{}}\n{FILLED}def take(one):\n    one.scalar(1)\n", "take(TABLE[ctx.key])"),
    ],
)
def test_a_table_that_holds_other_things_too(tmp_path: Path, filled: str, use: str) -> None:
    """Its engine becomes async, and nothing is said of an object that may be no session."""
    a = source_analysis(tmp_path, f"{IMPORTS}{filled}{ROUTE}{use}{WITH_ENGINE}")
    changed = converted(a)
    assert "async with create_async_session(TABLE['engine']) as s:\n        await s.commit()" in changed
    assert "create_async_engine(2)" in changed
    assert use in changed
    assert codes(a) == []


def test_the_pair_of_two_tables(tmp_path: Path) -> None:
    """The engine that stays sync goes to the other one, whatever the keys are."""
    filled = "TABLE, OLD, KEY = {}, {}, made()\nTABLE[KEY], OLD[KEY] = create_engine(2), eng\n"
    a = source_analysis(tmp_path, f"{IMPORTS}{filled}{ROUTE}OLD{WITH_ENGINE.replace("'engine'", 'KEY')}")
    assert "OLD[KEY] = create_async_engine(2), eng" in converted(a)
    assert codes(a) == []


def test_the_pair_of_a_table(tmp_path: Path) -> None:
    """Each item of what is unpacked goes to its own key."""
    filled = "TABLE = {}\nTABLE['engine'], TABLE['cache'] = create_engine(2), made()\n"
    a = source_analysis(tmp_path, f"{IMPORTS}{filled}{ROUTE}TABLE['cache'].scalar(1){WITH_ENGINE}")
    changed = converted(a)
    assert "TABLE['cache'] = create_async_engine(2), made()" in changed
    assert "async with create_async_session(TABLE['engine']) as s:\n        await s.commit()" in changed
    assert "    TABLE['cache'].scalar(1)" in changed
    assert codes(a) == []


NAMED = f"TABLE = {{}}\nKEY = 'engine'\n{FILLED.replace("'engine'", 'KEY')}"
OF_NAMED = "\n    with create_session(TABLE[KEY]) as s:\n        s.commit()\n"


@pytest.mark.parametrize(
    ("filled", "use"),
    [
        (NAMED, "TABLE[KEY].dispose()"),
        (NAMED, "for one in TABLE.values():\n        one.dispose()"),
        (NAMED, "for key, one in TABLE.items():\n        if key == KEY:\n            one.dispose()"),
        (f"{NAMED}def item(key):\n    return TABLE[key]\n", "item('engine').dispose()"),
        (f"{NAMED}def end(one):\n    one.dispose()\n", "end(TABLE[KEY])"),
    ],
)
def test_the_end_of_an_engine_beside_other_things(tmp_path: Path, filled: str, use: str) -> None:
    """Only an engine has this method, of all that a table may hold, and it has to be awaited."""
    a = source_analysis(tmp_path, f"{IMPORTS}{filled}{ROUTE}{use}{OF_NAMED}")
    [(text, code)] = blocked(a)
    assert (text.endswith(".dispose()"), code) == (True, "CV022")
    assert "AsyncEngine = ..." in a.entries[0].fix or "annotate the object" in a.entries[0].fix


@pytest.mark.parametrize("annotation", ["Engine", "AsyncEngine"])
def test_the_end_of_an_engine_with_an_annotation(tmp_path: Path, annotation: str) -> None:
    """A variable says what the item is, also one that is written after the entry."""
    imports = f"from sqlalchemy.ext.asyncio import AsyncEngine\n{IMPORTS}"
    use = f"last: {annotation} = TABLE[KEY]\n    last.dispose()"
    a = source_analysis(tmp_path, f"{imports}{NAMED}{ROUTE}{use}{OF_NAMED}")
    assert "await last.dispose()" in converted(a)
    assert codes(a) == []


def test_the_end_of_an_engine_that_is_cast(tmp_path: Path) -> None:
    """It is an engine there, whatever else the table holds."""
    a = source_analysis(tmp_path, f"{IMPORTS}{NAMED}{ROUTE}cast(Engine, TABLE[KEY]).dispose(){OF_NAMED}")
    assert "await cast(AsyncEngine, TABLE[KEY]).dispose()" in converted(a)
    assert codes(a) == []


@pytest.mark.parametrize(
    ("use", "asked", "found"),
    [
        ("isinstance(TABLE[ctx.key], Session)", ["sqlalchemy.orm.Session"], []),
        ("event.listen(TABLE[ctx.key], 'x', made)", [], ["CV030"]),
    ],
)
def test_what_shows_that_an_item_of_a_table_may_be_a_session(
    tmp_path: Path, use: str, asked: list[str], found: list[str]
) -> None:
    """There is a question or a finding, as for any object that may be one."""
    a = source_analysis(tmp_path, f"{IMPORTS}TABLE = {{}}\n{FILLED}{ROUTE}{use}{WITH_ENGINE}")
    assert [*a.class_questions.values()] == asked
    assert [code for _, code in blocked(a)] == found


@pytest.mark.parametrize(
    "filled",
    [
        "STATE['new'] = create_session_factory(engine)",
        "STATE.setdefault('new', create_session_factory(engine))",
        "STATE.update({'new': create_session_factory(engine), 'm': 2})",
        "STATE.update(new=create_session_factory(engine), m=2)",
        "STATE.update({'m': 2}, new=create_session_factory(engine))",
    ],
)
def test_a_session_factory_beside_other_things(tmp_path: Path, filled: str) -> None:
    """The sessions that it makes are entered and awaited, as those of one in a variable."""
    source = f"STATE = {{}}\nasync def start():\n    {filled}\n    STATE['n'] = 1\n"
    a = source_analysis(tmp_path, f"{IMPORTS}{source}{ROUTE}with STATE['new']() as s:\n        s.commit()\n")
    changed = converted(a)
    assert "async with STATE['new']() as s:\n        await s.commit()" in changed
    assert filled.replace("create_session_factory", "create_async_session_factory") in changed
    assert codes(a) == []


def test_a_table_of_tables(tmp_path: Path) -> None:
    """The keys of the inner ones are known, whatever that of the outer one is."""
    source = "STATE = {}\nasync def start(key):\n    STATE[key] = {'new': create_session_factory(engine), 'n': 1}\n"
    use = "with STATE[ctx.key]['new']() as s:\n        s.commit()\n"
    a = source_analysis(tmp_path, f"{IMPORTS}{source}{ROUTE}{use}")
    assert f"async {use.replace('s.commit', 'await s.commit')}" in converted(a)
    assert codes(a) == []


@pytest.mark.parametrize("table", ["{'engine': engine, 'cache': made()}", "(engine, made())"])
def test_a_table_that_no_code_fills(tmp_path: Path, table: str) -> None:
    """All that it holds is in sight, so an item that may be a session has its finding."""
    route = f"{ROUTE}TABLE[ctx.key].scalar(1)\n    create_session(engine).flush()\n"
    a = source_analysis(tmp_path, f"{IMPORTS}TABLE = {table}\n{route}")
    assert codes(a) == ["CV022"]


def test_a_table_with_engines_of_both_kinds(tmp_path: Path) -> None:
    """Each key has its own."""
    source = "TABLE = {}\nTABLE['engine'] = create_engine(2)\nTABLE['old'] = eng\n"
    script = "def script():\n    with create_session(TABLE['old']) as s:\n        s.commit()\n"
    a = source_analysis(tmp_path, f"{IMPORTS}{source}{script}{ROUTE}session.flush(){WITH_ENGINE}")
    changed = converted(a)
    assert script in changed
    assert "async with create_async_session(TABLE['engine']) as s:\n        await s.commit()" in changed
    assert codes(a) == []


KEEPS = (
    "class Engines:\n    def __init__(self):\n        self._made = {{}}\n    def of(self, kind):\n"
    "        if kind not in self._made:\n            {}\n        return self._made[kind]\nengines = Engines()\n"
)
OF_ENGINES = f"{ROUTE}with create_session(engines.of('a')) as s:\n        return s.scalar(1)\n"


NEEDS_ENGINE = "it needs an async engine"


@pytest.mark.parametrize(
    "added",
    [
        "self._made[kind] = create_engine(2)",
        "self._made.setdefault(kind, create_engine(2))",
        "one = create_engine(2)\n            self._made[kind] = one",
        "self._made.update({kind: create_engine(2)})",
    ],
)
def test_the_engines_that_an_object_keeps(tmp_path: Path, added: str) -> None:
    """They are not followed, so one entry where they are made names what has to be called instead."""
    a = source_analysis(tmp_path, f"{IMPORTS}{KEEPS.format(added)}{OF_ENGINES}")
    assert blocked(a) == [("create_engine(2)", "CV011")]
    [entry] = a.entries
    assert "`self._made`" in entry.message
    assert "call `kwik.database.create_async_engine`" in entry.fix
    assert NEEDS_ENGINE not in entry.fix


def test_the_engines_that_a_constructor_keeps(tmp_path: Path) -> None:
    """It does not run in the event loop, and a method that does takes them out."""
    made = "self._made = {}\n        self._made['a'] = create_engine(2)"
    source = KEEPS.format("pass").replace("self._made = {}", made)
    a = source_analysis(tmp_path, f"{IMPORTS}{source}{OF_ENGINES}")
    assert blocked(a) == [("create_engine(2)", "CV011")]


def test_the_session_factories_that_an_object_keeps(tmp_path: Path) -> None:
    """The one entry is at the outer call, which cannot be async with a sync engine."""
    keeps = KEEPS.format("self._made[kind] = create_session_factory(create_engine(2))")
    a = source_analysis(tmp_path, f"{IMPORTS}{keeps}{ROUTE}engines.of('a')\n    session.flush()\n")
    assert blocked(a) == [("create_session_factory(create_engine(2))", "CV011")]
    assert "call `kwik.database.create_async_session_factory`" in a.entries[0].fix
    assert a.entries[0].fix.endswith(NEEDS_ENGINE)


@pytest.mark.parametrize(
    "source",
    [
        f"{KEEPS.format('self._made[kind] = create_engine(2)')}def script():\n    return engines.of('a')\n{USED}",
        f"{KEEPS.format('self._made[kind] = eng')}{ROUTE}return session.scalar(engines.of('a').name)\n",
        # The function gives it back too, and so it is followed.
        (
            "class Engines:\n    def __init__(self):\n        self._made = {}\n    def of(self, kind):\n"
            "        one = self._made.get(kind)\n        if one is None:\n            one = create_engine(2)\n"
            f"            self._made[kind] = one\n        return one\nengines = Engines()\n{OF_ENGINES}"
        ),
    ],
)
def test_an_object_whose_engines_are_right(tmp_path: Path, source: str) -> None:
    """Only sync code uses them, they are none of kwik, or they become async."""
    assert blocked(source_analysis(tmp_path, f"{IMPORTS}{source}")) == []


def test_an_object_that_keeps_what_it_reads(tmp_path: Path) -> None:
    """It has data in it and no session, which has its own finding where it is used."""
    made = "self._made = {}\n        self._made['a'] = made(create_session(engine))"
    source = f"{KEEPS.format('pass').replace('self._made = {}', made)}{ROUTE}engines.of('a')\n    session.flush()\n"
    a = source_analysis(tmp_path, f"{IMPORTS}{source}")
    assert "CV011" not in {code for _, code in blocked(a)}


PUT = "def put(name, value):\n    {}\n"
IN_TABLE = f"{ROUTE}with create_session(TABLE['a']) as s:\n        return s.scalar(1)\n"
IN_VARIABLE = f"{ROUTE}with create_session(MADE) as s:\n        return s.scalar(1)\n"


@pytest.mark.parametrize(
    ("source", "kept"),
    [
        (f"TABLE = {{}}\n{PUT.format('TABLE[name] = value')}put('a', create_engine(2))\n{IN_TABLE}", "TABLE"),
        (f"TABLE = {{}}\n{PUT.format('TABLE.update({name: value})')}put('a', create_engine(2))\n{IN_TABLE}", "TABLE"),
        (
            (
                "TABLE = {}\ndef put(name: str, value: Engine) -> None:\n    TABLE[name] = value\n"
                f"new = create_engine(2)\nput('a', new)\n{IN_TABLE}"
            ),
            "TABLE",
        ),
        (
            f"MADE = None\n{PUT.format('global MADE')}    MADE = value\nput('a', create_engine(2))\n{IN_VARIABLE}",
            "MADE",
        ),
        (
            (
                f"class All:\n    made = {{}}\n{PUT.format('All.made[name] = value')}put('a', create_engine(2))\n"
                f"{ROUTE}return create_session(All.made['a']).scalar(1)\n"
            ),
            "All.made",
        ),
        (
            (
                "class All:\n    def __init__(self, engine):\n        self.made = {}\n"
                "        self.made['a'] = engine\n    def of(self, name):\n        return self.made[name]\n"
                f"all_ = All(create_engine(2))\n{ROUTE}return create_session(all_.of('a')).scalar(1)\n"
            ),
            "self.made",
        ),
        (
            (
                "class All:\n    made = None\n    def put(self, engine):\n        self.made = engine\n"
                f"all_ = All()\nall_.put(create_engine(2))\n{ROUTE}return create_session(all_.made).scalar(1)\n"
            ),
            "self.made",
        ),
        (
            (
                "class All:\n    made = None\n    @classmethod\n    def put(cls, engine):\n        cls.made = engine\n"
                f"All.put(create_engine(2))\n{ROUTE}return create_session(All.made).scalar(1)\n"
            ),
            "cls.made",
        ),
        (
            (
                "def put(app, engine):\n    app.state.made = engine\nput(made(), create_engine(2))\n"
                f"{ROUTE}return create_session(ctx.request.app.state.made).scalar(1)\n"
            ),
            "app.state.made",
        ),
        (
            (
                f"TABLE = {{}}\n{PUT.format('TABLE[name] = value')}put('a', create_engine(2))\n"
                f"new = create_session_factory(TABLE['a'])\n{ROUTE}return new().scalar(1)\n"
            ),
            "TABLE",
        ),
    ],
)
def test_an_engine_that_a_function_keeps(tmp_path: Path, source: str, kept: str) -> None:
    """What the function gets is not followed to where it is used, so there is an entry where it is made."""
    a = source_analysis(tmp_path, f"{IMPORTS}{source}")
    assert blocked(a) == [("create_engine(2)", "CV011")]
    [entry] = a.entries
    assert f"`{kept}`" in entry.message
    assert "call `kwik.database.create_async_engine`" in entry.fix
    assert entry.fix.endswith(", and listen on its `sync_engine`")


STARTS = "async def start(app, state, registry):\n    {}\n"
"""The code of a lifespan, which makes what the routes use."""


@pytest.mark.parametrize(
    ("made", "read"),
    [
        ("app.state.engine = create_engine(2)", "ctx.request.app.state.engine"),
        ("app.state.engines['a'] = create_engine(2)", "ctx.request.app.state.engines['a']"),
        ("app.state.engines.update(a=create_engine(2))", "ctx.request.app.state.engines['a']"),
        ("new = create_engine(2)\n    app.state.engine = new", "ctx.request.app.state.engine"),
        ("state.engine = create_engine(2)", "ctx.request.state.engine"),
        ("Registry.made['a'] = create_engine(2)", "Registry.made['a']"),
        ("Registry().made['a'] = create_engine(2)", "Registry().made['a']"),
    ],
)
def test_an_engine_that_is_kept_where_it_is_made(tmp_path: Path, made: str, read: str) -> None:
    """Nothing says of such an object what it has, so there is an entry there too."""
    source = f"class Registry:\n    made = {{}}\n{STARTS.format(made)}{ROUTE}return create_session({read}).scalar(1)\n"
    a = source_analysis(tmp_path, f"{IMPORTS}{source}")
    assert blocked(a) == [("create_engine(2)", "CV011")]


def test_an_engine_that_another_module_gets(tmp_path: Path) -> None:
    """The variable is one of a module, and code outside of it gives it its value."""
    start = "from app import state\nasync def start(app):\n    state.engine = create_engine(2)\n"
    route = f"from app import state\n{ROUTE}return create_session(state.engine).scalar(1)\n"
    a = source_analysis(tmp_path, f"{IMPORTS}{route}", state="engine = None\n", start=start)
    assert blocked(a) == [("create_engine(2)", "CV011")]


@pytest.mark.parametrize(
    "source",
    [
        # it is followed there, and becomes async
        (
            f"class Db:\n    made = None\n{STARTS.format('Db.made = create_engine(2)')}"
            f"{ROUTE}return create_session(Db.made).scalar(1)\n"
        ),
        f"MADE = None\nasync def start():\n    global MADE\n    MADE = create_engine(2)\n{IN_VARIABLE}",
        # async code uses another one, or none
        f"{STARTS.format('app.state.engine = create_engine(2)')}{ROUTE}return ctx.request.app.state.cache\n",
        "def start(app):\n    app.state.engine = create_engine(2)\ndef script(app):\n    app.state.engine.dispose()\n",
        f"{STARTS.format('app.state.engine = eng')}{ROUTE}return ctx.request.app.state.engine\n",
        # only the object itself reads it, and nothing of it needs an async one
        f"class Db:\n    def open(self):\n        self.made = create_engine(2)\n{ROUTE}return ctx.state\n",
    ],
)
def test_an_engine_that_is_right_where_it_is_kept(tmp_path: Path, source: str) -> None:
    """There is nothing to say of it."""
    a = source_analysis(tmp_path, f"{IMPORTS}{source}{USED.replace('def route', 'def other')}")
    assert blocked(a) == []


def test_an_engine_that_a_constructor_gives_another_object(tmp_path: Path) -> None:
    """It is no attribute of the object that is made."""
    source = "class Own:\n    def __init__(self, app):\n        app.state.engine = create_engine(2)\nOwn(made())\n"
    a = source_analysis(
        tmp_path, f"{IMPORTS}{source}{ROUTE}return create_session(ctx.request.app.state.engine).scalar(1)\n"
    )
    assert blocked(a) == [("create_engine(2)", "CV011")]


@pytest.mark.parametrize(
    ("made", "expected"),
    [
        ("main.state.SessionLocal = create_session_factory(engine)", ["create_session_factory(engine)"]),
        (
            "main.state.engine = engine\nmain.state.SessionLocal = create_session_factory(engine)",
            ["create_session_factory(engine)"],
        ),
        ("Local = create_session_factory(engine)\nmain.state.SessionLocal = Local", ["create_session_factory(engine)"]),
        ("main.state.SessionLocal = create_async_session_factory(engine)", []),
        ("main.state.engine = engine", []),
    ],
)
def test_the_session_factory_of_an_application_of_its_own(tmp_path: Path, made: str, expected: list[str]) -> None:
    """The dependency of kwik that gives each route its session reads it, and nothing in sight does."""
    source = (
        "from fastapi import FastAPI\nfrom kwik.database import create_async_session_factory\n"
        f"engine = create_engine(2)\nmain = FastAPI()\n{made}\n{ROUTE}return session.scalar(1)\n"
    )
    assert blocked(source_analysis(tmp_path, source)) == [(code, "CV011") for code in expected]


PUTS = "def put(self, engine):\n        self.made = engine\n"
TAKES_OUT = "def of(self):\n        return create_session(self.made)\n"


@pytest.mark.parametrize(("of_base", "own"), [(PUTS, TAKES_OUT), (TAKES_OUT, PUTS)])
def test_an_engine_that_another_class_of_the_family_reads(tmp_path: Path, of_base: str, own: str) -> None:
    """The attribute is the same one."""
    source = (
        f"class Base:\n    {of_base}class All(Base):\n    {own}all_ = All()\n"
        f"all_.put(create_engine(2))\n{ROUTE}return all_.of().scalar(1)\n"
    )
    assert ("create_engine(2)", "CV011") in blocked(source_analysis(tmp_path, f"{IMPORTS}{source}"))


def test_a_session_factory_that_a_function_keeps(tmp_path: Path) -> None:
    """The one entry is at the outer call."""
    source = f"TABLE = {{}}\n{PUT.format('TABLE[name] = value')}put('a', create_session_factory(create_engine(2)))\n"
    a = source_analysis(tmp_path, f"{IMPORTS}{source}{ROUTE}TABLE['a']\n    session.flush()\n")
    assert blocked(a) == [("create_session_factory(create_engine(2))", "CV011")]
    assert a.entries[0].fix.endswith(NEEDS_ENGINE)


@pytest.mark.parametrize(
    "source",
    [
        # only sync code uses the table
        f"TABLE = {{}}\n{PUT.format('TABLE[name] = value')}put('a', create_engine(2))\ndef script():\n    TABLE['a']\n",
        # what it gets is none of kwik
        f"TABLE = {{}}\n{PUT.format('TABLE[name] = value')}put('a', eng)\n{ROUTE}TABLE['a']\n",
        # it keeps something else, or nothing
        f"TABLE = {{}}\n{PUT.format('TABLE[name] = made(value)')}put('a', create_engine(2))\n{ROUTE}TABLE['a']\n",
        f"TABLE = {{}}\n{PUT.format('found = {}')}    found[name] = value\nput('a', create_engine(2))\n{ROUTE}TABLE\n",
        # async code only puts it there
        f"TABLE = {{}}\n{PUT.format('TABLE[name] = value')}{ROUTE}put('a', create_engine(2))\n",
        f"TABLE = {{}}\n{PUT.format('TABLE.update({name: value})')}{ROUTE}put('a', create_engine(2))\n",
        f"MADE = None\n{PUT.format('global MADE')}    MADE = value\n{ROUTE}put('a', create_engine(2))\n",
        # it is what a session factory makes, and not what makes one
        (
            f"TABLE = {{}}\n{PUT.format('TABLE[name] = value')}new = create_session_factory(create_engine(2))\n"
            f"put('a', new())\n{ROUTE}TABLE['a']\n"
        ),
        # async code reads one of the same name from another object
        (
            "class All:\n    def put(self, engine):\n        self.made = engine\nall_ = All()\n"
            "class Other:\n    def __init__(self):\n        self.made = 1\nother = Other()\n"
            f"all_.put(create_engine(2))\n{ROUTE}return other.made\n"
        ),
        (
            "def put(app, engine):\n    app.state.made = engine\nput(made(), create_engine(2))\n"
            f"{ROUTE}return ctx.request.made\n"
        ),
        (
            "class All:\n    def put(self, engine):\n        self.made = engine\nall_ = All()\n"
            f"all_.put(create_engine(2))\n{ROUTE}return ctx.state.made\n"
        ),
        # what an object is made with is followed
        (
            "class All:\n    def __init__(self, engine):\n        self.made = engine\n    def of(self):\n"
            f"        return self.made.url\nall_ = All(create_engine(2))\n{ROUTE}return all_.of()\n"
        ),
        # the code is followed, and the engine becomes async
        f"TABLE = {{}}\nTABLE['a'] = create_engine(2)\n{IN_TABLE}",
    ],
)
def test_an_engine_that_a_function_keeps_for_no_async_code(tmp_path: Path, source: str) -> None:
    """There is nothing to say of it."""
    a = source_analysis(tmp_path, f"{IMPORTS}{source}{USED.replace('def route', 'def other')}")
    assert blocked(a) == []


# -- a factory of kwik that is a value ---------------------------------------------------------------------------

NEW = "Callable[[Engine], Session]"
TAKES = (
    f"class Db:\n    def __init__(self, new: {NEW}):\n        self.new = new\n"
    "    def go(self):\n        with self.new(engine) as s:\n            s.commit()\n"
)
OWN_NEW = (
    "class Db:\n    def __init__(self, new=None):\n        self.new = {}\n"
    "    def go(self):\n        with self.new(engine) as s:\n            s.commit()\n"
)


@pytest.mark.parametrize(
    ("source", "line"),
    [
        (f"def go(new: {NEW} = create_session):\n    new(engine).commit()\n{ROUTE}go()\n", "def go(new: "),
        (f"def go(*, new=create_session):\n    new(engine).commit()\n{ROUTE}go()\n", "def go(*, "),
        (f"@dataclass\nclass Db:\n    new: {NEW} = create_session\n{ROUTE}Db().new(engine).commit()\n", "    new: "),
        (f"{TAKES}{ROUTE}Db(create_session).go()\n", "    Db("),
        (f"{TAKES}{ROUTE}Db(new=ctx.state or create_session).go()\n", "    Db("),
        (f"{TAKES}db = Db(create_session)\n{ROUTE}db.go()\n", "db = "),
        (f"def go(new):\n    new(engine).commit()\n{ROUTE}go(create_session)\n", "    go("),
        (f"{ROUTE}anyio.to_thread.run_sync(create_session, engine)\n", "    anyio."),
        (f"{OWN_NEW.format('create_session')}{ROUTE}Db().go()\n", "        self.new = "),
        (f"{OWN_NEW.format('new or create_session')}{ROUTE}Db().go()\n", "        self.new = "),
        (f"def give():\n    return create_session\n{ROUTE}give()(engine).commit()\n", "    return "),
        (f"class Db:\n    new = staticmethod(create_session)\n{ROUTE}Db.new(engine).commit()\n", "    new = "),
        (f"NEW = {{'main': create_session}}\n{ROUTE}NEW['main'](engine).commit()\n", "NEW = "),
        (f"NEW = {{}}\nNEW['main'] = create_session\n{ROUTE}NEW['main'](engine).commit()\n", "NEW['main'] = "),
        (f"class Db:\n    new = create_session\n{ROUTE}type(made).new(engine).commit()\n", "    new = "),
        # variables that are not followed: their calls stay as they are
        (f"{ROUTE}make = ctx.state or create_session\n    make(engine).commit()\n", "    make = "),
        (f"{ROUTE}make, n = create_session, 1\n    make(engine).commit()\n", "    make, n = "),
        (f"{ROUTE}make = made\n    if ctx:\n        make = create_session\n    make(engine)\n", "        make = "),
        (f"make: {NEW} = create_session\n{ROUTE}make(engine).commit()\n", "make: "),
    ],
)
def test_a_factory_that_is_a_value(tmp_path: Path, source: str, line: str) -> None:
    """Only its calls change, so one entry says what to give in its place."""
    a = source_analysis(tmp_path, f"{IMPORTS}{source}    create_session(engine).flush()\n")
    [entry] = [entry for entry in a.entries if "create_session" in entry.message]
    assert entry.code == "CV011"
    assert f"{HEADER}{IMPORTS}{source}".splitlines()[entry.line - 1].startswith(line)
    assert "give `kwik.database.create_async_session`" in entry.fix
    assert entry.fix.endswith(NEEDS_ENGINE)


@pytest.mark.parametrize(
    "source",
    [
        f"make = partial(create_session, engine)\n{ROUTE}make().commit()\n    ",
        f"{ROUTE}make = create_session\n    make(engine).commit()\n    ",
        f"make = create_session\n{ROUTE}make(engine).commit()\n    ",
        f"make = None\ndef start():\n    global make\n    make = create_session\n{ROUTE}make(engine).commit()\n    ",
        f"{ROUTE}print(create_session is made, create_session == made)\n    ",
        f"{OWN_NEW.format('create_session')}class Own(Hook):\n    def fire(self):\n        Db().go()\n{ROUTE}",
        f"{ROUTE}print(callable(create_session), isinstance(create_session, type))\n    ",
        f"{TAKES}class Own(Hook):\n    def fire(self):\n        Db(create_session)\n{ROUTE}",
        f"class Own(Hook):\n    def fire(self, new=create_session):\n        new(eng).commit()\n{ROUTE}",
    ],
)
def test_a_factory_that_is_no_value(tmp_path: Path, source: str) -> None:
    """It is rewritten where it is called, or nothing calls it, or it is in code that stays sync."""
    a = source_analysis(tmp_path, f"{IMPORTS}{source}create_session(engine).flush()\n")
    assert [entry for entry in a.entries if "create_session" in entry.message] == []


def test_a_factory_that_is_a_value_in_a_project_that_stays_sync(tmp_path: Path) -> None:
    """Nothing changes there, so there is nothing to give in its place."""
    source = f"{TAKES}def script():\n    Db(create_session).go()\n"
    a = source_analysis(tmp_path, f"{IMPORTS}{source}", kept=f"from app.m import Db\nDb(create_session)\n{USED}")
    assert codes(a) == []


# -- models that get sessions of both kinds --------------------------------------------------------------------

MODEL = (
    "class Job(BaseModel):\n    model_config = {'arbitrary_types_allowed': True}\n    session: Session\n"
    "    def run(self):\n        return 1\n"
)
BOTH = f"{ROUTE}return Job(session=session).run()\ndef script():\n    return Job(session=Session(eng)).run()\n"


@pytest.mark.parametrize(
    "other",
    [
        "def script():\n    Job(session=Session(eng))\n",
        "class Own(Hook):\n    def script(self, s: Session):\n        Job(session=s)\n",
    ],
)
def test_a_model_that_gets_sessions_of_both_kinds(tmp_path: Path, other: str) -> None:
    """Pydantic checks the class of what it gets, so one annotation is not enough: one finding at the class."""
    a = source_analysis(tmp_path, f"{MODEL}{BOTH.partition('def script')[0]}{other}")
    [entry] = a.entries
    assert (entry.code, entry.line) == ("CV020", a.facts.symbols.classes["app.m.Job"].span.line)
    assert "`session`" in entry.message
    assert "`app.m.route`" in entry.message
    assert ".script`" in entry.message
    assert a.retyped_attributes == {}


@pytest.mark.parametrize(
    "source",
    [
        f"from sqlalchemy.ext.asyncio import AsyncSession as A\n{MODEL.replace(': Session', ': Session | A')}{BOTH}",
        f"{MODEL}{BOTH.partition('def script')[0]}",
        f"{MODEL}def script{BOTH.partition('def script')[2]}",
        f"{MODEL}{MODEL.replace('Job', 'Old')}{BOTH.replace('Job(session=Session', 'Old(session=Session')}",
        f"{MODEL.replace('(BaseModel)', '')}    def __init__(self, session): self.session = session\n{BOTH}",
    ],
)
def test_a_model_that_is_right(tmp_path: Path, source: str) -> None:
    """It names both classes, gets one kind only, or checks nothing."""
    assert codes(source_analysis(tmp_path, source)) == []


# -- the items of a dictionary ---------------------------------------------------------------------------------


@pytest.mark.parametrize(
    ("body", "line"),
    [
        ("cap = {'session': session, 'n': 1}\n    cap['session'].flush()\n", "await cap['session'].flush()"),
        ("cap = {'session': session, 'n': 1}\n    cap.get('session').flush()\n", "await cap.get('session').flush()"),
        ("cap = {'a': session, 'old': Session(eng)}\n    cap['a'].flush()\n", "await cap['a'].flush()"),
        ("cap = {'a': session, 'old': Session(eng)}\n    cap['old'].flush()\n", "    cap['old'].flush()"),
        ("cap = {'a': session, 'n': {'b': 1, 's': session}}\n    cap['n']['s'].flush()\n", "await cap['n']['s']"),
        ("cap = {'a': session, 'n': 1}\n    take(cap)\n", "await take(cap)"),
    ],
)
def test_an_item_of_a_dictionary_with_a_constant_key(tmp_path: Path, body: str, line: str) -> None:
    """It is the one that is written there, whatever the others are."""
    take = "def take(cap: dict[str, Session]):\n    cap['a'].flush()\n"
    a = source_analysis(tmp_path, f"{take}{ROUTE}{body}    session.scalar(1)\n")
    assert line in converted(a)
    assert codes(a) == []


@pytest.mark.parametrize(
    "body",
    [
        "cap = {'a': session, 'n': 1}\n    cap[ctx.key].flush()\n",
        "cap = {'a': 1, 'n': 1}\n    cap['a'] = session\n    cap['a'].flush()\n",
        "cap = {'a': 1, **{'a': session}}\n    cap['a'].flush()\n",
        "cap = {'a': session, 'n': 1}\n    cap = {'b': 1}\n    cap['a'].flush()\n",
    ],
)
def test_an_item_of_a_dictionary_that_is_not_certain(tmp_path: Path, body: str) -> None:
    """Any item may be meant, so the call is reported as before."""
    a = source_analysis(tmp_path, f"{ROUTE}{body}    session.scalar(1)\n")
    assert codes(a) == ["CV022"]


# -- what the constructor of a class gets ----------------------------------------------------------------------

REPO = (
    "class Repo:\n    def __init__(self, session: Session):\n        self.session = session\n"
    "    def all(self):\n        return self.session.scalars(1)\n"
)


@pytest.mark.parametrize(
    ("other", "is_retyped"),
    [
        ("class Own(Hook):\n    def fire(self, session: Session):\n        Repo(session)\n", True),
        ("class Own(Hook):\n    def fire(self):\n        Repo(Session(eng))\n", False),
        ("def script():\n    Repo(Session(eng))\n", False),
    ],
)
def test_a_constructor_that_a_library_leads_to_as_well(tmp_path: Path, other: str, *, is_retyped: bool) -> None:
    """Its annotation is that of the methods, which await, unless a call gives it a sync session."""
    a = source_analysis(tmp_path, f"{REPO}{other}{ROUTE}return Repo(session).all()\n")
    assert "Repo.all" in names(a)
    assert ("app.m.Repo.__init__" in a.retyped_functions) == is_retyped


# -- a call in a quoted annotation -----------------------------------------------------------------------------


def quoted(tmp_path: Path, annotation: str) -> Project:
    """Convert a route whose parameter has a quoted annotation."""
    source = (
        "from typing import Annotated\nfrom fastapi import APIRouter, Depends\n"
        "from kwik.database import create_engine, create_session, create_session_factory\n"
        "from sqlalchemy.orm import Session\nengine = create_engine(1)\nSessionLocal = create_session_factory(engine)\n"
        "Db = 'Annotated[Session, Depends(create_session_factory(engine))]'\nrouter = APIRouter()\n"
        "@router.get('/')\ndef read(s: Annotated[Session, Depends(lambda: SessionLocal())]):\n    s.scalar(1)\n"
        f"@router.get('/a')\ndef route(s: '{annotation}'):\n    return s.scalar(1)\n"
    )
    return convert_files(tmp_path, {"src/app/m.py": source})


@pytest.mark.parametrize(
    "annotation",
    [
        "Annotated[Session, Depends(create_session_factory(engine))]",
        "Annotated[Session, Depends(create_session_factory(create_engine(1)))]",
        "Annotated[Session, Depends(lambda: create_session(engine))]",
        "Db",
    ],
)
def test_a_factory_that_a_quoted_annotation_calls(tmp_path: Path, annotation: str) -> None:
    """Nothing rewrites the call there, so it is not known what comes from it."""
    done = quoted(tmp_path, annotation)
    assert len(done.entries) == 1
    assert f"def route(s: '{annotation}'):\n    return s.scalar(1)" in done.files["src/app/m.py"]


def test_a_session_factory_that_a_quoted_annotation_calls(tmp_path: Path) -> None:
    """That call stays as it is anywhere, and gives an async session once the factory does."""
    done = quoted(tmp_path, "Annotated[Session, Depends(lambda: SessionLocal())]")
    assert done.entries == []
    assert "    return await s.scalar(1)" in done.files["src/app/m.py"]
