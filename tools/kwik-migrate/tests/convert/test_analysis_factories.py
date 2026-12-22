"""Tests for sessions that come through a function of the library, a lambda or a parameter that makes them."""

import re
from pathlib import Path

import pytest
from kwik_migrate.convert.analysis import Analysis

from .conftest import analyse_, check_invariants, project
from .snippets import (
    HEADER,
    ROUTE,
    assert_nothing_left,
    blocked,
    codes,
    converted_sources,
    copy_converted,
    names,
    source_analysis,
)

IMPORTS = (
    "from collections.abc import Callable\nfrom contextlib import (\n"
    "    AbstractContextManager, ExitStack, closing, nullcontext\n)\nfrom dataclasses import dataclass\n"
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


@pytest.mark.parametrize(
    ("factory", "target"),
    [("create_session_factory", "create_session_factory"), ("Session", "Session"), ("sessionmaker", "sessionmaker")],
)
def test_partial_with_a_factory_that_is_not_followed(tmp_path: Path, factory: str, target: str) -> None:
    """It would make a sync object of an engine that is async: one finding where it is made."""
    a = source_analysis(tmp_path, f"{IMPORTS}{USED}make = partial({factory}, engine)\n")
    [item] = a.blocked
    assert (item.code, item.target, item.holder, item.cause) == ("CV030", target, "app.m", None)


def test_a_session_that_an_exit_stack_enters(tmp_path: Path) -> None:
    """Only the stack has to change, and its session is awaited."""
    body = "with ExitStack() as stack:\n        s = stack.enter_context(create_session(engine))\n        s.commit()\n"
    a = source_analysis(tmp_path, f"{IMPORTS}{ROUTE}{body}")
    assert "await s.commit()" in converted(a)
    [item] = a.blocked
    assert (item.code, item.target) == ("CV030", "enter_context")
    assert item.fix is not None
    assert "enter_async_context" in item.fix


def test_a_session_that_an_async_exit_stack_enters(tmp_path: Path) -> None:
    """The same once the finding is followed."""
    body = (
        "async with AsyncExitStack() as stack:\n        s = await stack.enter_async_context(create_session(engine))\n"
        "        s.commit()\n"
    )
    route = ROUTE.replace("def route", "async def route")
    a = source_analysis(tmp_path, f"from contextlib import AsyncExitStack\n{IMPORTS}{route}{body}")
    source = converted(a)
    assert "await stack.enter_async_context(create_async_session(engine))\n        await s.commit()" in source
    assert blocked(a) == []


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
