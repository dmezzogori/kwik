"""Tests for what becomes a coroutine, what is awaited and what is reported instead."""

import os
import subprocess
import sys
from pathlib import Path
from textwrap import indent

import pytest
from kwik_migrate.convert import tasks
from kwik_migrate.convert.analysis import Analysis, CallSite, extend_with_fixtures
from kwik_migrate.convert.tasks import Task

from .conftest import FIXTURES, analyse_, analyse_backwards, check_invariants, last_call, project


def test_route_and_helpers_async(convert_roots: Path) -> None:
    """A route and what it calls are converted when they lead to a coroutine."""
    assert {"app.api.list_books", "app.common.load"} <= analyse_(convert_roots).to_async


def test_main_block_is_a_caller_not_a_root(convert_roots: Path) -> None:
    """What a ``__main__`` block calls is converted, and the block is reported."""
    a = analyse_(convert_roots)
    assert {"app.bootstrap.setup_db", "app.common.load"} <= a.to_async
    assert any(e.code == "CV022" and "app.bootstrap" in e.message for e in a.entries)


def test_keep_sync_shared_helper_split(convert_roots: Path) -> None:
    """A helper that async code and code that stays sync share is not converted."""
    a = analyse_(convert_roots)
    assert "app.common.count_users" in a.split_needed
    assert "app.tools.report.report" not in a.split_needed
    assert "app.tools.report.report" not in a.to_async


def test_forced_override_never_removed(convert_index: Path) -> None:
    """An override of a coroutine of kwik is converted although code that stays sync calls it."""
    a = analyse_(convert_index)
    assert "app.crud.books.BooksCRUD.create" in a.to_async
    assert any(e.code == "CV022" and "app.tools.importer" in e.message for e in a.entries)


def test_store_methods_forced_and_helpers_seeded(convert_index: Path) -> None:
    """The methods of a store are forced, and what they call on the session they are given converts it."""
    a = analyse_(convert_index)
    assert "app.auth.Store.get" in a.forced
    assert "app.auth.Store._row" in a.to_async


def test_override_lacking_added_param(convert_index: Path) -> None:
    """An override without a parameter that 2.0 passes is reported."""
    assert any(e.code == "CV026" and "context" in e.message for e in analyse_(convert_index).entries)


def test_dispatch_table_caller_reported(convert_roots: Path) -> None:
    """A function that is only kept in a table is converted, and nothing says that it is awaited."""
    assert any(e.code == "CV022" and "list_things" in e.message for e in analyse_(convert_roots).entries)


def test_already_async_entry_seeds_helper(convert_roots: Path) -> None:
    """A function that is ``async def`` already leads to coroutines as a route does."""
    assert "app.already.helper" in analyse_(convert_roots).to_async


def test_external_override_reported(convert_roots: Path) -> None:
    """A method that a library calls stays sync and is reported."""
    assert any(e.code == "CV031" and "PasswordCheck.check" in e.message for e in analyse_(convert_roots).entries)


HEADER = (
    "import asyncio\nimport functools\nfrom contextlib import contextmanager\nfrom functools import partial\n"
    "import anyio\nimport sqlalchemy\nfrom fastapi import APIRouter, Depends\n"
    "from kwik.crud import Context, crud_users\nfrom kwik.database import (\n"
    "    create_engine, create_session, create_session_factory, session_scope\n)\n"
    "from kwik.testing.fixtures import rolled_back_session\n"
    "from pydantic import BaseModel, field_validator\nfrom sqlalchemy import event\n"
    "from sqlalchemy.orm import Session\nfrom vendor import Hook, made, wrap\n"
    "router = APIRouter()\neng = sqlalchemy.create_engine('x')\n"
)
KWIK = "crud_users.get(entity_id=1, context=None)"
LOAD = f"def load():\n    return {KWIK}\n"
READ = "def read(session: Session):\n    return session.scalar(1)\n"
ROUTE = "@router.get('/')\ndef route(session: Session, ctx: Context):\n    "


def source_analysis(tmp_path: Path, source: str, **files: str) -> Analysis:
    """Analyse a module ``app.m`` with the usual imports before ``source``; ``app.kept`` stays sync."""
    (tmp_path / "pyproject.toml").write_text('[tool.kwik-migrate]\nkeep_sync = ["app.kept"]\n', encoding="utf-8")
    others = {f"src/app/{name}.py": HEADER + text for name, text in files.items()}
    a = analyse_(tmp_path, project(tmp_path, {"src/app/m.py": HEADER + source, **others}))
    check_invariants(a)
    return a


def text_at(analysis: Analysis, site: CallSite) -> str:
    """Return the code at a place, which is on one line."""
    code = analysis.facts.symbols.index.modules[site.module].wrapper.module.code
    return code.splitlines()[site.line - 1][site.column : site.end_column]


def awaited(analysis: Analysis) -> list[str]:
    """Return the code of the calls that get an ``await``."""
    return [text_at(analysis, site) for site in analysis.await_sites]


def blocked(analysis: Analysis) -> list[tuple[str, str | None]]:
    """Return the code of what is not awaited, each with the code of its finding."""
    return [(text_at(analysis, item.site), item.code) for item in analysis.blocked]


def codes(analysis: Analysis) -> list[str]:
    """Return the codes of the entries."""
    return [entry.code for entry in analysis.entries]


def names(analysis: Analysis) -> set[str]:
    """Return the converted functions, without the module they are in."""
    return {name.split(".", 2)[2] for name in analysis.to_async}


# -- where an await can stand ----------------------------------------------------------------------------------


IN_CLASS = "class K{}:\n    {}def x(self, *args):\n        return load()\n"


@pytest.mark.parametrize(
    ("source", "converted", "left"),
    [
        # Any function that calls a coroutine of kwik is converted, whether or not something is known to call it.
        ("", "", []),
        ("def f():\n    return [load() for _ in made()]\n", "f", []),
        ("def f():\n    return sum(x for x in load())\n", "f", []),
        ("def f():\n    return lambda x=load(): x\n", "f", []),
        ("def f():\n    return lambda: load()\n", "", ["CV030"]),
        ("def f():\n    return any(load() for _ in made())\n", "", ["CV034"]),
        ("def f():\n    return ','.join(load() for _ in made())\n", "", ["CV034"]),
        ("def f():\n    return made(load() for _ in made())\n", "", ["CV030"]),
        ("def f():\n    return [load() for _ in (load() for _ in 'ab')]\n", "f", ["CV030"]),
        (IN_CLASS.format("", "").replace("x(", "__init__("), "", ["CV030"]),
        (IN_CLASS.format("", "").replace("x(", "__call__("), "K.__call__", []),
        (IN_CLASS.format("", "@property\n    "), "", ["CV030"]),
        (IN_CLASS.format("", "@functools.cached_property\n    "), "", ["CV030"]),
        (IN_CLASS.format("(BaseModel)", "@field_validator('x')\n    "), "", ["CV030"]),
        ("@event.listens_for(Session, 'x')\ndef on(s):\n    load()\n", "", ["CV030"]),
        ("def on(s):\n    load()\nevent.listen(Session, 'x', on)\n", "", ["CV030"]),
        ("def f():\n    yield load()\n", "", ["CV030"]),
        ("def key(x):\n    return load()\ndef f(xs):\n    return sorted(xs, key=key)\n", "", ["CV030"]),
        ("class K:\n    x = load()\n", "", ["CV022"]),
        ("load()\n", "", ["CV022"]),
        # A decorator for sync and async functions returns either of two functions.
        (
            (
                "def deco(f):\n    async def outer():\n        load()\n    def inner():\n        load()\n"
                "    return outer if made() else inner\n"
            ),
            "",
            ["CV030"],
        ),
        # A dependency may be an async generator, but not with ``yield from``.
        ("def dep():\n    yield load()\nx = Depends(dep)\n", "dep", []),
        ("def dep():\n    yield from load()\nx = Depends(dep)\n", "", ["CV030"]),
    ],
)
def test_where_an_await_stands(tmp_path: Path, source: str, converted: str, left: list[str]) -> None:
    """A function is converted by what is directly in its body; a call that cannot be awaited there is reported."""
    a = source_analysis(tmp_path, LOAD + source)
    assert names(a) == {"load", converted} - {""}
    assert blocked(a) == [("load()", code) for code in left]
    assert awaited(a) == [KWIK] + ["load()"] * (source.count("load()") - len(left))


@pytest.mark.parametrize(
    ("source", "table", "site"),
    [
        (f"{LOAD}def main():\n    asyncio.run(load())\n", "run_sites", "load()"),
        (f"{LOAD}async def main():\n    await asyncio.gather(*[load() for _ in 'ab'])\n", "run_sites", "load()"),
        (f"{LOAD}async def main(group):\n    group.create_task(load())\n", "run_sites", "load()"),
        (f"{LOAD}async def main():\n    await asyncio.to_thread(load)\n", "offload_sites", "asyncio.to_thread(load)"),
        (
            f"{LOAD}async def main():\n    await anyio.to_thread.run_sync(partial(load))\n",
            "offload_sites",
            "anyio.to_thread.run_sync(partial(load))",
        ),
    ],
)
def test_a_coroutine_that_something_else_runs(tmp_path: Path, source: str, table: str, site: str) -> None:
    """It gets no ``await`` of its own, and does not convert the function around it."""
    a = source_analysis(tmp_path, source)
    assert (names(a), awaited(a), blocked(a)) == ({"load"}, [KWIK], [])
    assert [text_at(a, found) for found in getattr(a, table)] == [site]


def test_a_thread_that_gets_a_function_through_a_variable(tmp_path: Path) -> None:
    """The call that starts it cannot be replaced by a call of the function."""
    a = source_analysis(tmp_path, f"{LOAD}async def main():\n    p = partial(load)\n    await asyncio.to_thread(p)\n")
    assert (a.offload_sites, blocked(a)) == ({}, [("load", "CV022"), ("asyncio.to_thread(p)", "CV022")])


def test_asyncio_run_below_async_code(tmp_path: Path) -> None:
    """It fails in a running event loop, so what calls it there is converted; a route has a thread of its own."""
    fetch = "async def fetch(): ...\ndef get():\n    return asyncio.run(fetch())\n"
    a = source_analysis(tmp_path, f"{fetch}{ROUTE}get()\n")
    assert (names(a), a.loop_sites) == (set(), {})
    a = source_analysis(tmp_path, f"{fetch}{ROUTE}get()\n    {KWIK}\n")
    assert names(a) == {"get", "route"}
    assert [text_at(a, site) for site in a.loop_sites] == ["asyncio.run(fetch())"]


def test_code_that_is_async_already(tmp_path: Path) -> None:
    """What is awaited is left alone, and so is a coroutine that is passed on."""
    source = (
        f"async def load():\n    return await {KWIK}\n"
        "async def f(session: Session):\n    async with session.begin():\n        await session.flush()\n"
        "    return await asyncio.gather(load(), load())\n"
    )
    a = source_analysis(tmp_path, source)
    assert (a.to_async, a.await_sites, a.enter_sites, a.blocked, a.entries) == (frozenset(), {}, {}, (), ())


# -- sessions --------------------------------------------------------------------------------------------------


def test_a_session_converts_what_runs_in_the_event_loop(tmp_path: Path) -> None:
    """A function with a session that no async code is known to call may be a sync one's."""
    a = source_analysis(tmp_path, READ)
    assert (a.to_async, a.blocked) == (frozenset(), ())
    a = source_analysis(tmp_path, f"{READ}{ROUTE}return read(session)\n")
    assert (names(a), awaited(a)) == ({"read", "route"}, ["session.scalar(1)", "read(session)"])
    # What a converted function calls gets its session, although no root leads there.
    a = source_analysis(tmp_path, f"{READ}def f(session: Session):\n    {KWIK}\n    read(session)\n")
    assert names(a) == {"read", "f"}


@pytest.mark.parametrize(
    ("entered", "target"),
    [
        ("session.begin()", "AsyncSession.begin"),
        ("session", "Session"),
        ("session_scope(session=session)", "kwik.database.session_scope"),
        ("rolled_back_session(made())", "kwik.testing.fixtures.transactions.rolled_back_session"),
        ("create_session(made())", "Session"),
        ("create_engine(1).connect()", "AsyncEngine.connect"),
    ],
)
def test_async_with_converts_as_an_await_does(tmp_path: Path, entered: str, target: str) -> None:
    """``async with`` stands where ``await`` does, and what it enters is not awaited."""
    a = source_analysis(tmp_path, f"{ROUTE}with {entered} as s:\n        s.info\n")
    assert (names(a), awaited(a)) == ({"route"}, [])
    assert {text_at(a, site): found for site, found in a.enter_sites.items()} == {entered: target}


@pytest.mark.parametrize(
    "entered", ["Session(eng)", "eng.connect()", "session_scope(session=Session(eng))", "open('x')"]
)
def test_what_stays_sync_is_entered_as_before(tmp_path: Path, entered: str) -> None:
    """A session of a sync engine keeps the function and the factory as they are."""
    a = source_analysis(tmp_path, f"{ROUTE}with {entered} as s:\n        s.close()\n")
    assert (a.to_async, a.enter_sites, a.factory_sites, a.blocked) == (frozenset(), {}, {}, ())


ENGINE = "engine = create_engine(1)\nLocal = create_session_factory(engine)\n"
GET_DB = "def get_db():\n    db = Local()\n    yield db\n    db.close()\n"
USES_DB = f"{ENGINE}{GET_DB}@router.get('/')\ndef route(db: Session = Depends(get_db)):\n    db.flush()\n"


def factories(analysis: Analysis) -> list[str]:
    """Return the code of the factories that are rewritten."""
    return [text_at(analysis, site) for site in analysis.factory_sites]


def test_the_factories_of_a_session_are_rewritten_with_it(tmp_path: Path) -> None:
    """Those that nothing async needs are not."""
    a = source_analysis(tmp_path, f"{USES_DB}other = create_engine(2)\n")
    assert (names(a), awaited(a)) == ({"get_db", "route"}, ["db.close()", "db.flush()"])
    assert factories(a) == ["create_engine(1)", "create_session_factory(engine)", "Local()"]


def test_a_factory_that_a_sync_root_needs(tmp_path: Path) -> None:
    """All that depends on it stays sync, which is reported once, where it is made."""
    kept = "from app.m import Local\ndef report():\n    with Local() as s:\n        s.flush()\n"
    a = source_analysis(tmp_path, USES_DB, kept=kept)
    assert (a.to_async, a.await_sites, a.factory_sites) == (frozenset(), {}, {})
    assert codes(a) == ["CV020"]
    assert "app.kept.report" in a.entries[0].message
    assert "app.m.get_db" in a.entries[0].message
    assert {item.entry for item in a.blocked} == set(a.entries)
    # A name that is passed on, as to ``Depends``, reads nothing.
    a = source_analysis(tmp_path, USES_DB, kept="from app.m import get_db\ndef report():\n    return Depends(get_db)\n")
    assert names(a) == {"get_db", "route"}


@pytest.mark.parametrize(
    ("source", "is_rewritten", "left"),
    [
        # A plain function that only makes the session.
        ("def new() -> Session:\n    return create_session(engine)\n", True, []),
        ("def new() -> Session:\n    s = create_session(engine)\n    s.add(1)\n    return s\n", True, []),
        # A constructor returns nothing, and a context manager of its own cannot await.
        (
            (
                "class H:\n    def __init__(self):\n        self.s = create_session(engine)\n"
                "def new() -> Session:\n    return H().s\n"
            ),
            False,
            [("create_session(engine)", "CV030")],
        ),
        (
            (
                "@contextmanager\ndef work():\n    with create_session(engine) as s:\n        yield s\n"
                "def new() -> Session:\n    with work() as s:\n        return s\n"
            ),
            False,
            [("create_session(engine)", "CV030")],
        ),
    ],
)
def test_a_function_that_makes_a_session(
    tmp_path: Path, source: str, *, is_rewritten: bool, left: list[tuple[str, str]]
) -> None:
    """It may stay sync when nothing in it has to be awaited; if not, what uses the session stays as it is."""
    a = source_analysis(tmp_path, f"engine = create_engine(1)\n{source}{ROUTE}return new().scalar(1)\n")
    assert names(a) == ({"route"} if is_rewritten else set())
    assert factories(a) == (["create_engine(1)", "create_session(engine)"] if is_rewritten else [])
    assert blocked(a) == left + ([] if is_rewritten else [("new().scalar(1)", "CV030")])


def test_a_function_that_is_async_already_uses_a_factory(tmp_path: Path) -> None:
    """Its calls are awaited when the factory is rewritten: there, or not at all."""
    a = source_analysis(tmp_path, "async def f():\n    create_session(create_engine(1)).flush()\n")
    assert (awaited(a), len(a.factory_sites)) == (["create_session(create_engine(1)).flush()"], 2)
    source = "def g():\n    s = create_session(1)\n    async def f():\n        s.flush()\n    asyncio.run(f())\n"
    a = source_analysis(tmp_path, source)
    assert (a.await_sites, a.factory_sites) == ({}, {})
    assert blocked(a) == [("create_session(1)", "CV022"), ("s.flush()", "CV022")]
    assert codes(a) == ["CV022"]


@pytest.mark.parametrize(
    "use", ["s.flush()", "with s:\n        pass", "read(s)", "create_session(engine)", "read(create_session(engine))"]
)
def test_sync_code_with_what_becomes_async(tmp_path: Path, use: str) -> None:
    """Code outside the event loop that shares a factory with a route is reported."""
    script = f"def new() -> Session:\n    return create_session(engine)\ndef script():\n    s = new()\n    {use}\n"
    a = source_analysis(tmp_path, f"engine = create_engine(1)\n{READ}{script}{ROUTE}new().flush()\n")
    assert names(a) == {"route"}
    assert codes(a) == ["CV022"]
    assert "app.m.script" in a.entries[0].message


# -- the sync side ---------------------------------------------------------------------------------------------


KEPT_READ = "from app.m import read\ndef report():\n    return read(Session(eng))\n"


def test_a_helper_of_both_sides(tmp_path: Path) -> None:
    """It is reported with a root of each side; without an async root it just stays sync."""
    a = source_analysis(tmp_path, f"{READ}{ROUTE}return read(session)\n", kept=KEPT_READ)
    assert (a.to_async, a.split_needed) == (frozenset(), {"app.m.read": ("app.m.route", "app.kept.report")})
    [entry] = a.entries
    assert (entry.code, "`app.m.route`" in entry.message, "`app.kept.report`" in entry.message) == ("CV020", True, True)
    a = source_analysis(tmp_path, READ, kept=KEPT_READ)
    assert (a.to_async, a.split_needed, a.entries) == (frozenset(), {}, ())


def test_a_test_is_no_reason_to_split(tmp_path: Path) -> None:
    """A test of code that stays sync has to use a sync session."""
    test = (
        "from app.m import read\nfrom sqlalchemy.orm import Session\ndef test_x(session: Session):\n    read(session)\n"
    )
    files = {"tests/test_m.py": test, "src/app/m.py": HEADER + READ, "src/app/kept.py": HEADER + KEPT_READ}
    (tmp_path / "pyproject.toml").write_text('[tool.kwik-migrate]\nkeep_sync = ["app.kept"]\n', encoding="utf-8")
    a = analyse_(tmp_path, project(tmp_path, files))
    assert (a.to_async, a.split_needed, a.entries) == (frozenset(), {}, ())


def test_the_code_of_a_module_that_stays_sync(tmp_path: Path) -> None:
    """The setting covers what runs when the module is imported or started."""
    kept = "from app.m import read\nif __name__ == '__main__':\n    read(made())\n"
    a = source_analysis(tmp_path, f"{READ}{ROUTE}return read(session)\n", kept=kept)
    assert a.split_needed == {"app.m.read": ("app.m.route", "app.kept")}


def test_a_function_that_is_given_a_sync_session(tmp_path: Path) -> None:
    """The call that gives it is no async one, whatever makes it."""
    a = source_analysis(tmp_path, f"{READ}{ROUTE}return read(Session(eng))\n")
    assert (a.to_async, a.split_needed, a.blocked) == (frozenset(), {}, ())
    assert a.pinned == {"app.m.read": "app.m.route"}
    a = source_analysis(tmp_path, f"{READ}{ROUTE}return read(Session(eng)), read(session)\n")
    assert (a.to_async, list(a.split_needed)) == (frozenset(), ["app.m.read"])
    # A session that is not proven to be sync pins nothing.
    a = source_analysis(tmp_path, f"{READ}{ROUTE}return read(made()), read(session)\n")
    assert names(a) == {"read", "route"}


def test_a_function_run_by_run_sync(tmp_path: Path) -> None:
    """It has the sync session, and so has what it calls; only a coroutine of kwik cannot be called there."""
    source = f"{READ}def work(s: Session):\n    read(s)\n    s.flush()\n"
    a = source_analysis(tmp_path, f"{source}async def f(session: Session):\n    await session.run_sync(work)\n")
    assert (a.to_async, a.blocked) == (frozenset(), ())
    assert a.pinned == {"app.m.read": "app.m.work", "app.m.work": "app.m.work"}
    a = source_analysis(
        tmp_path, f"{READ}async def f(session: Session):\n    await session.run_sync(lambda s: read(s))\n"
    )
    assert (a.to_async, a.pinned) == (frozenset(), {"app.m.read": "app.m.f"})
    a = source_analysis(tmp_path, f"async def f(session: Session):\n    await session.run_sync(lambda s: {KWIK})\n")
    assert blocked(a) == [(KWIK, "CV030")]


def test_an_event_loop_of_its_own(tmp_path: Path) -> None:
    """Code that stays sync may start one: what runs in it is not on its side."""
    kept = "from app.m import entry\ndef main():\n    asyncio.run(entry(made()))\n"
    a = source_analysis(tmp_path, f"{READ}async def entry(session: Session):\n    read(session)\n", kept=kept)
    assert (names(a), awaited(a)) == ({"read"}, ["session.scalar(1)", "read(session)"])


def test_a_function_on_a_connection_is_left_alone(tmp_path: Path) -> None:
    """Migrations work on a sync connection: they are not converted, and nothing is said of them."""
    a = source_analysis(
        tmp_path, f"{LOAD}def up(conn: sqlalchemy.engine.Connection):\n    load()\n    conn.execute(1)\n"
    )
    assert (names(a), a.excluded, a.entries) == ({"load"}, {"app.m.up"}, ())
    assert blocked(a) == [("load()", None)]


# -- families --------------------------------------------------------------------------------------------------


FAMILY = (
    "class A:\n    def go(self): ...\n"
    f"class B(A):\n    def go(self):\n        {KWIK}\n"
    "class C(A):\n    def go(self):\n        return 1\n"
)
CALLS_IT = "def f(a: A):\n    a.go()\n"


def test_a_family_is_converted_together(tmp_path: Path) -> None:
    """One method that awaits converts what it overrides, and what overrides that."""
    a = source_analysis(tmp_path, FAMILY + CALLS_IT)
    assert (names(a), awaited(a)) == ({"A.go", "B.go", "C.go", "f"}, [KWIK, "a.go()"])


@pytest.mark.parametrize(
    ("member", "code", "place"),
    [
        ("class D(A, Hook):\n    def go(self): ...\n", "CV031", "app.m.D.go"),
        ("class D(A):\n    def go(self):\n        yield 1\n", "CV022", "app.m.D.go"),
        ("class D(A):\n    @property\n    def go(self): ...\n", "CV022", "app.m.D.go"),
        ("class D(A):\n    def go(self): ...\nD().s = Session(eng)\n", None, ""),
    ],
)
def test_one_member_keeps_a_family_sync(tmp_path: Path, member: str, code: str | None, place: str) -> None:
    """The reason is reported once, however many of the methods call a coroutine."""
    more = f"class E(A):\n    def go(self):\n        {KWIK}\n"
    a = source_analysis(tmp_path, FAMILY + CALLS_IT + more + member)
    if code is None:
        assert names(a) == {"A.go", "B.go", "C.go", "D.go", "E.go", "f"}
        return
    assert (a.to_async, codes(a)) == (frozenset(), [code])
    assert place in a.entries[0].message
    assert blocked(a) == [(KWIK, code), (KWIK, code)]


def test_a_family_with_a_member_that_stays_sync(tmp_path: Path) -> None:
    """The members that both sides need are one finding."""
    kept = "from app.m import C\ndef report():\n    C().go()\n"
    a = source_analysis(tmp_path, f"{FAMILY}{CALLS_IT}{ROUTE}f(made())\n", kept=kept)
    assert (a.to_async, list(a.split_needed)) == (frozenset(), ["app.m.A.go", "app.m.B.go", "app.m.C.go"])
    assert codes(a) == ["CV020"]
    # A method that async code does not lead to is not split, but its coroutine is still not awaited.
    a = source_analysis(tmp_path, FAMILY, kept=kept)
    assert (a.to_async, a.split_needed, codes(a)) == (frozenset(), {}, ["CV022"])


def test_the_stub_of_a_protocol_follows_a_class_that_names_it(tmp_path: Path) -> None:
    """A call through the protocol is not proven, so it has to be edited."""
    source = (
        "from typing import Protocol\nclass P(Protocol):\n    def go(self): ...\n"
        f"class K(P):\n    def go(self):\n        {KWIK}\n"
        "def f(p: P):\n    p.go()\n"
    )
    a = source_analysis(tmp_path, source)
    assert (names(a), awaited(a), blocked(a)) == ({"P.go", "K.go"}, [KWIK], [("p.go()", "CV022")])
    a = source_analysis(tmp_path, source.replace("K(P)", "K"))
    assert names(a) == {"K.go"}


def test_a_forced_family_wins_over_what_stays_sync(tmp_path: Path) -> None:
    """Kwik awaits it, also in a module that stays sync; what it calls runs in the event loop, then."""
    kept = (
        "from kwik.crud import AutoCRUD\nclass Books(AutoCRUD):\n"
        "    def create(self, *, obj_in, context):\n        return self.check(context)\n"
        "    def check(self, context):\n        return context.session.scalar(1)\n"
        "class More(Books):\n    def create(self, *, obj_in, context): ...\n"
        "def run():\n    Books().create(obj_in=1, context=None)\n"
    )
    a = source_analysis(tmp_path, "", kept=kept)
    assert a.forced == {"app.kept.Books.create", "app.kept.More.create"}
    assert a.to_async == a.forced
    assert a.split_needed == {"app.kept.Books.check": ("app.kept.Books.create", "app.kept.Books.check")}
    assert codes(a) == ["CV020", "CV022"]


# -- what kwik awaits ------------------------------------------------------------------------------------------


OVERRIDE = "from kwik.dependencies.token import _get_auth_session_store as key\napp = made()\n"
STORE = (
    "class Store:\n    def __init__(self, session):\n        self.db = session\n"
    "    def get(self, session_id):\n        return self.db.get(1, session_id)\n    def other(self): ...\n"
)


@pytest.mark.parametrize(
    "use",
    [
        "from kwik import Kwik\nKwik(settings=1, auth_session_store=Store(None))\n",
        "from kwik import Kwik\nstore = Store(None)\nKwik(settings=1, auth_session_store=store if made() else None)\n",
        "from kwik import Kwik\ndef make(request):\n    return Store(None)\nKwik(auth_session_store_factory=make)\n",
        "from kwik import Kwik\nKwik(auth_session_store_factory=lambda request: Store(None))\n",
        "import kwik\nclass A(kwik.Kwik):\n    def f(self):\n        super().__init__(auth_session_store=Store(1))\n",
        f"{OVERRIDE}def make():\n    yield Store(None)\napp.dependency_overrides[key] = make\n",
        f"{OVERRIDE}app.dependency_overrides.update({{key: lambda: Store(None)}})\n",
        f"{OVERRIDE}def test(monkeypatch):\n    monkeypatch.setitem(app.dependency_overrides, key, Store)\n",
        "from kwik.auth import revoke_session\ndef end():\n    revoke_session(session_id=1, store=Store(None))\n",
    ],
)
def test_the_stores_of_a_project(tmp_path: Path, use: str) -> None:
    """The methods of the protocol are forced; the session a store is given is an async one, whatever its name."""
    a = source_analysis(tmp_path, STORE + use)
    assert (a.stores, a.forced) == ({"app.m.Store"}, {"app.m.Store.get"})
    assert "self.db.get(1, session_id)" in awaited(a)


def test_a_class_that_is_no_store(tmp_path: Path) -> None:
    """The name of an argument is not enough."""
    a = source_analysis(tmp_path, f"{STORE}made(store=Store(None), auth_session_store=Store(None))\n")
    assert (a.stores, a.forced, a.to_async) == (frozenset(), frozenset(), frozenset())


@pytest.mark.parametrize(
    ("parameters", "is_reported"),
    [("*, user, roles", True), ("*, user, roles, context", False), ("*, user, **more", False)],
)
def test_a_parameter_added_by_an_override(tmp_path: Path, parameters: str, *, is_reported: bool) -> None:
    """2.0 passes it by name."""
    source = "from kwik.crud.users import _CRUDUsers\nclass Users(_CRUDUsers):\n"
    a = source_analysis(tmp_path, f"{source}    def has_roles(self, {parameters}): ...\n")
    assert a.forced == {"app.m.Users.has_roles"}
    assert codes(a) == ["CV026"] * is_reported


def test_a_generator_in_the_place_of_a_coroutine_is_not_forced(tmp_path: Path) -> None:
    """Nothing can await it once converted."""
    source = "from kwik.crud import AutoCRUD\nclass Books(AutoCRUD):\n    def get_multi(self, **_):\n        yield 1\n"
    assert source_analysis(tmp_path, source).forced == frozenset()


# -- functions that nothing calls ------------------------------------------------------------------------------


@pytest.mark.parametrize(
    ("source", "expected"),
    [
        (f"{LOAD}table = {{'a': load}}\n", ["CV022"]),
        (f"{LOAD}made(load)\ntable = [load]\n", ["CV022"]),
        (f"{LOAD}x = Depends(load)\n", []),
        # What calls it from the table has to await it, although others do.
        (f"{LOAD}table = [load]\ndef f():\n    load()\n", ["CV011"]),
        (f"@made.command()\n{LOAD}", ["CV022"]),
        (f"@wrap\n{LOAD}", ["CV022"]),
        (LOAD, []),
    ],
)
def test_a_converted_function_that_is_passed_on(tmp_path: Path, source: str, expected: list[str]) -> None:
    """Nothing says that its caller awaits it, unless it is registered."""
    a = source_analysis(tmp_path, source)
    assert "load" in names(a)
    assert codes(a) == expected
    assert ("app.m.load" in a.uncalled) == (source == LOAD)


def test_a_decorator_of_the_project_calls_what_is_converted(tmp_path: Path) -> None:
    """Its wrapper has to await, unless it has another one for coroutines."""
    deco = "def deco(fn):\n    def inner(*args):\n        return [fn(*args)]\n    return inner\n"
    a = source_analysis(tmp_path, f"{deco}@deco\n{LOAD}def f():\n    load()\n")
    assert (names(a), blocked(a)) == ({"load"}, [("fn(*args)", "CV022"), ("load()", "CV022")])
    both = deco.replace(
        "    return inner", "    async def outer(*args):\n        return await fn(*args)\n    return outer or inner"
    )
    a = source_analysis(tmp_path, f"{both}@deco\n{LOAD}")
    assert (names(a), blocked(a)) == ({"load"}, [])


def test_contextmanager_needs_a_sync_generator(tmp_path: Path) -> None:
    """A dependency that becomes an async generator cannot be used as a context manager, or be read by hand."""
    dep = "def dep():\n    yield crud_users.get(entity_id=1, context=None)\nx = Depends(dep)\n"
    a = source_analysis(
        tmp_path, f"{dep}def f():\n    with contextmanager(dep)() as y:\n        return y, next(dep())\n"
    )
    assert (names(a), blocked(a), codes(a)) == ({"dep"}, [("dep", "CV022"), ("dep()", "CV022")], ["CV022"])


def test_registrations_that_were_not_followed(tmp_path: Path) -> None:
    """Each is one entry to review."""
    a = source_analysis(tmp_path, "router.add_api_route('/', lambda: 1)\n" * 2)
    assert [(e.code, e.severity, e.line) for e in a.entries] == [
        ("CV011", "review", HEADER.count("\n") + 1),
        ("CV011", "review", HEADER.count("\n") + 2),
    ]


def test_the_fix_of_a_main_block(tmp_path: Path) -> None:
    """A script is started by the runner; other code at the top of a module is not."""
    a = source_analysis(
        tmp_path, f"{LOAD}if __name__ == '__main__':\n    load()\n", other="from app.m import load\nload()\n"
    )
    fixes = {e.path.name: e.fix or "" for e in a.entries}
    assert "runner.script(main)" in fixes["m.py"]
    assert "runner.script" not in fixes["other.py"]


# -- tasks of Celery -------------------------------------------------------------------------------------------


TASKS = (
    "from celery import Celery, shared_task\nqueue = Celery('x')\n"
    f"{LOAD}@queue.task\ndef send():\n    load()\n"
    "@shared_task(bind=True)\ndef store(self):\n    with create_session(create_engine(1)) as s:\n        s.flush()\n"
    "@queue.task\ndef add(x):\n    return x + 1\n"
)


def test_a_task_never_becomes_a_coroutine(tmp_path: Path) -> None:
    """One that reaches a coroutine is left as it is, and has no other finding."""
    a = source_analysis(tmp_path, TASKS)
    assert {name: task.state for name, task in a.tasks.items()} == {
        "app.m.add": "untouched",
        "app.m.send": "reported",
        "app.m.store": "reported",
    }
    assert (names(a), a.factory_sites, a.entries) == ({"load"}, {}, ())
    assert blocked(a) == [("load()", None)]


def test_a_task_of_a_supported_shape(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    """Its body becomes async, so what is in it is awaited; the function itself does not change."""
    monkeypatch.setattr(tasks, "SHAPES", (lambda info, _: "plain" if info.name.endswith("store") else None,))
    a = analyse_(tmp_path, project(tmp_path, {"src/app/m.py": HEADER + TASKS}))
    assert a.tasks["app.m.store"] == Task("app.m.store", "split", "plain")
    assert "app.m.store" not in a.to_async
    assert awaited(a) == [KWIK, "s.flush()"]
    assert len(a.factory_sites) == len(("create_session", "create_engine"))


# -- fixtures --------------------------------------------------------------------------------------------------


def test_the_calls_that_only_the_fixtures_explain(tmp_path: Path) -> None:
    """They are awaited like the others, and what is said of a closure that nothing seemed to call is gone."""
    conftest = (
        "import pytest\nfrom app.m import load\n@pytest.fixture\ndef make():\n"
        "    def _make():\n        return load()\n    return _make\n"
    )
    test = "def helper(make):\n    make()\ndef test_a(make):\n    make()\ndef test_b(make):\n    assert make\n"
    files = {"src/app/m.py": HEADER + LOAD, "tests/conftest.py": conftest, "tests/test_m.py": test}
    symbols = project(tmp_path, files)
    first = analyse_(tmp_path, symbols)
    assert not any(name.startswith("tests.test_m") for name in first.to_async)
    assert codes(first) == ["CV022"]

    bodies = [symbols.functions[f"tests.test_m.{name}"].node.body for name in ("helper", "test_a")]

    class Graph:
        calls = dict.fromkeys(map(last_call, bodies), "tests.conftest.make.<locals>._make")

    second = extend_with_fixtures(first, Graph())
    check_invariants(second)
    assert second.to_async - first.to_async == {"tests.test_m.helper", "tests.test_m.test_a"}
    assert first.to_async <= second.to_async
    assert (codes(second), second.await_sites.keys() > first.await_sites.keys()) == ([], True)
    assert extend_with_fixtures(second, Graph()) == second


# -- every project ---------------------------------------------------------------------------------------------


PROJECTS = ("convert_index", "convert_roots", "convert_sessions")


@pytest.mark.parametrize("name", PROJECTS)
def test_the_rewrite_can_rely_on_the_analysis(name: str) -> None:
    """The data is consistent, and the same whatever the order of the files."""
    a = analyse_(FIXTURES / name)
    check_invariants(a)
    assert a == analyse_(FIXTURES / name) == analyse_backwards(FIXTURES / name)


SEEDED = """
import sys
from pathlib import Path
from tests.convert.conftest import analyse_
a = analyse_(Path(sys.argv[1]))
print(a.entries, a.blocked, a.await_sites, a.factory_sites, a.split_needed, a.pinned, a.sync_only, a.uncalled)
"""


def test_the_analysis_does_not_depend_on_hashes() -> None:
    """Every run gives the same data and the same text."""
    root = Path(__file__).resolve().parents[2]
    found = {
        subprocess.run(  # noqa: S603
            [sys.executable, "-c", SEEDED, str(FIXTURES / "convert_sessions")],
            env={**os.environ, "PYTHONHASHSEED": seed, "PYTHONPATH": str(root)},
            capture_output=True,
            text=True,
            check=True,
        ).stdout
        for seed in ("1", "2", "3")
    }
    assert len(found) == 1


# -- sessions without a type -----------------------------------------------------------------------------------


UNTYPED = (
    "engine = create_engine(1)\nLocal = create_session_factory(engine)\ndef get_session():\n    return Local()\n"
    "def get_engine():\n    return engine\ndef get_maker():\n    return Local\n"
    "async def make():\n    return Local()\n"
)


@pytest.mark.parametrize(
    ("body", "sites"),
    [
        ("s = get_session()\n    return s.scalar(1)", ["s.scalar(1)"]),
        ("return get_session().scalar(1)", ["get_session().scalar(1)"]),
        ("return get_maker()().scalar(1)", ["get_maker()().scalar(1)"]),
        ("return (made() or get_session()).info", []),
        ("return get_engine().dispose()", ["get_engine().dispose()"]),
        ("with get_engine().connect() as c:\n        c.execute(1)", ["c.execute(1)"]),
        ("with get_session() as s:\n        s.flush()", ["s.flush()"]),
        ("with get_session().begin():\n        pass", []),
        ("get_session().add(1)", []),
    ],
)
def test_the_origin_of_an_object_is_its_type(tmp_path: Path, body: str, sites: list[str]) -> None:
    """A function without annotations that gives what a factory of kwik makes gives a session, engine or connection."""
    a = source_analysis(tmp_path, f"{UNTYPED}@router.get('/')\ndef route():\n    {body}\n")
    assert awaited(a) == sites
    assert ("route" in names(a)) == bool(sites or "with" in body)
    assert (len(a.enter_sites), blocked(a)) == (body.count("with "), [])


def test_the_result_of_a_coroutine_without_a_type(tmp_path: Path) -> None:
    """``await`` gives what the function returns."""
    a = source_analysis(tmp_path, f"{UNTYPED}async def f():\n    return (await make()).scalar(1)\n")
    assert awaited(a) == ["(await make()).scalar(1)"]


def test_an_object_that_may_be_a_session(tmp_path: Path) -> None:
    """When its methods may be those of something else, what they are is for a person to say."""
    source = (
        f"{UNTYPED}@router.get('/')\ndef route(q):\n    s = get_session() if q else get_engine()\n    s.execute(1)\n"
    )
    a = source_analysis(tmp_path, f"{source}    get_session().flush()\n")
    assert awaited(a) == ["get_session().flush()"]
    assert blocked(a) == [("s.execute(1)", "CV022")]
    # The transaction of a session has the names of its methods.
    a = source_analysis(tmp_path, f"{ROUTE}with session.begin_nested() as nested:\n        nested.rollback()\n")
    assert (awaited(a), blocked(a)) == ([], [("nested.rollback()", "CV022")])


@pytest.mark.parametrize(
    ("helpers", "call", "uses"),
    [
        ("def helper(db):\n    return db.scalar(1)\n", "helper(session)", {"helper": ["db.scalar(1)"]}),
        ("def helper(db):\n    d = db\n    return d.scalar(1)\n", "helper(session)", {"helper": ["d.scalar(1)"]}),
        ("def helper(db):\n    with db.begin():\n        db.add(1)\n", "helper(session)", {"helper": ["db.begin()"]}),
        (
            "def first(x):\n    return second(x)\ndef second(db):\n    db.flush()\n    db.flush()\n",
            "first(session)",
            {"second": ["db.flush()", "db.flush()"]},
        ),
        (
            "class K:\n    def __init__(self, x):\n        self.db = x\n    def go(self):\n        self.db.get(1, 2)\n",
            "K(session).go()",
            {"K.go": ["self.db.get(1, 2)"]},
        ),
        # A converted function has the same problem.
        (f"def helper(db):\n    {KWIK}\n    db.flush()\n", "helper(session)", {"helper": ["db.flush()"]}),
        ("def helper(db):\n    db.add(1)\n    db.other()\n", "helper(session)", {}),
        ("def helper(db):\n    db.flush()\n", "helper(Session(eng))", {}),
        ("def helper(db):\n    db.flush()\n", "helper(made())", {}),
        ("def helper(db: Session):\n    db.flush()\n", "helper(session)", {}),
    ],
)
def test_an_async_session_given_to_a_parameter_without_a_type(
    tmp_path: Path, helpers: str, call: str, uses: dict[str, list[str]]
) -> None:
    """What the function does with it is not proven, so it is reported there, once for each function."""
    a = source_analysis(tmp_path, f"{helpers}{ROUTE}{call}\n    session.flush()\n")
    found: dict[str, list[str]] = {}
    for item in a.blocked:
        assert item.code == "CV022"
        found.setdefault(item.holder.removeprefix("app.m."), []).append(text_at(a, item.site))
    assert found == uses
    assert codes(a) == ["CV022"] * len(uses)


# -- calls under a decorator -----------------------------------------------------------------------------------


BOTH = (
    "def deco(fn):\n    if inspect.iscoroutinefunction(fn):\n        @functools.wraps(fn)\n"
    "        async def outer(*args):\n            made()\n            return await fn(*args)\n        return outer\n"
    "    @functools.wraps(fn)\n    def inner(*args):\n        result = fn(*args)\n        return result\n"
    "    return inner\n"
)
ASSIGNED = (
    "def deco(fn):\n    async def outer(*args):\n        return await fn(*args)\n"
    "    def inner(*args):\n        return fn(*args)\n"
    "    wrapper = outer if asyncio.iscoroutinefunction(fn) else inner\n    return functools.wraps(fn)(wrapper)\n"
)
PASSED = (
    "def deco(fn):\n    @functools.wraps(fn)\n    def inner(*args):\n        made()\n        return fn(*args)\n"
    "    return inner\n"
)
WRAPS = "def deco(fn):\n    def inner(*args):\n        {}\n    return inner\n"


@pytest.mark.parametrize(
    ("decorator", "use"),
    [
        (f"import inspect\n{BOTH}", "@deco"),
        (f"import inspect\ndef make(name):\n{indent(BOTH, '    ')}    return deco\n", "@make(1)"),
        (ASSIGNED, "@deco"),
        (PASSED, "@deco"),
        ("def deco(fn):\n    made(fn)\n    fn.tag = 1\n    return fn\n", "@deco"),
        ("def make(name):\n    def deco(fn):\n        return fn\n    return deco\n", "@make('x')"),
        (WRAPS.format("x = fn(*args)\n        return x"), "@deco"),
        ("import tenacity\n", "@tenacity.retry(stop=1)"),
        ("from tenacity import retry\n", "@retry"),
        ("import backoff\n", "@backoff.on_exception(1, 2)"),
        ("from typing_extensions import deprecated\n", "@deprecated('x')"),
        ("from pydantic import validate_call\n", "@validate_call"),
    ],
)
def test_a_decorator_that_gives_the_coroutine(tmp_path: Path, decorator: str, use: str) -> None:
    """A call of the function gives its coroutine, so the caller is converted as for any other function."""
    a = source_analysis(tmp_path, f"{decorator}{use}\n{LOAD}def f():\n    return load()\n")
    assert names(a) == {"load", "f"}
    assert awaited(a) == [KWIK, "load()"]
    assert (blocked(a), a.entries) == ([], ())


@pytest.mark.parametrize(
    ("decorator", "use"),
    [
        # What runs is not known, or not that.
        ("", "@wrap"),
        (WRAPS.format("x = fn(*args)\n        made(x)\n        return x"), "@deco"),
        (WRAPS.format("return [fn(*args)]"), "@deco"),
        (WRAPS.format("if made():\n            return 1\n        return fn(*args)"), "@deco"),
        (WRAPS.format("if made():\n            return fn(*args)"), "@deco"),
        (PASSED.replace("made()", "crud_users.get(entity_id=2, context=None)"), "@deco"),
        (BOTH.replace("inspect.iscoroutinefunction(fn)", "made()"), "@deco"),
        (BOTH.replace("await fn", "fn"), "@deco"),
    ],
)
def test_a_decorator_that_may_give_something_else(tmp_path: Path, decorator: str, use: str) -> None:
    """The caller has to be edited: it is one finding, with the function and its decorator."""
    source = f"import inspect\n{decorator}{use}\n{LOAD}def f():\n    load()\n    return load()\n"
    a = source_analysis(tmp_path, source)
    assert "load" in names(a)
    assert "f" not in names(a)
    assert [item for item in blocked(a) if item[0] == "load()"] == [("load()", "CV022")] * 2
    [entry] = [entry for entry in a.entries if "`app.m.f`" in entry.message]
    assert (entry.code, "`app.m.load`" in entry.message, use.partition("(")[0][1:] in entry.message) == (
        "CV022",
        True,
        True,
    )


def test_calls_that_are_not_proven_are_callers(tmp_path: Path) -> None:
    """A function that is also named somewhere has callers then, so that place is only to be reviewed."""
    a = source_analysis(tmp_path, f"@wrap\n{LOAD}table = [load]\ndef f():\n    load()\n")
    assert codes(a) == ["CV011", "CV022"]
    assert "app.m.f" in a.entries[1].message


def test_a_method_of_the_project_behind_a_class_of_kwik(tmp_path: Path) -> None:
    """Kwik has no public method that the table does not list, so the next class of the order may define it."""
    source = (
        "from kwik.crud import AutoCRUD\nclass Search:\n    def search(self):\n"
        f"        return {KWIK}\n    def _hidden(self):\n        return {KWIK}\n"
        "class Books(AutoCRUD, Search): ...\nbooks = Books()\n"
        "def f():\n    books.search()\ndef g():\n    books._hidden()\n"
    )
    a = source_analysis(tmp_path, source)
    assert names(a) == {"Search.search", "Search._hidden", "f"}
    assert blocked(a) == [("books._hidden()", "CV022")]


@pytest.mark.parametrize(
    "ending",
    [
        "    if made():\n        wrapper = outer\n    else:\n        wrapper = inner\n    return wrapper\n",
        "    wrapper = functools.wraps(f)(inner)\n    return wrapper\n",
        "    return inner\n",
    ],
)
def test_the_sync_variant_of_a_decorator_that_is_assigned_first(tmp_path: Path, ending: str) -> None:
    """A function with an async and a sync one in it that returns one of them has a variant for each kind."""
    source = "def deco(f):\n    async def outer():\n        load()\n    def inner():\n        load()\n"
    a = source_analysis(tmp_path, f"{LOAD}{source}{ending}")
    assert (names(a), awaited(a), blocked(a)) == ({"load"}, [KWIK, "load()"], [("load()", "CV030")])


@pytest.mark.parametrize("decorator", ["functools.lru_cache(maxsize=1)", "functools.lru_cache", "functools.cache"])
def test_a_cached_function_is_not_converted(tmp_path: Path, decorator: str) -> None:
    """The cache would keep a coroutine, which can be awaited once."""
    a = source_analysis(tmp_path, f"{LOAD}@{decorator}\ndef f():\n    return load()\ndef g():\n    return f()\n")
    assert (names(a), blocked(a)) == ({"load"}, [("load()", "CV030")])
