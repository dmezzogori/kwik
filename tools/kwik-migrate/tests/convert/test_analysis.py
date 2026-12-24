"""Tests for what becomes a coroutine, what is awaited and what is reported instead."""

import os
import subprocess
import sys
import time
from pathlib import Path

import pytest
from kwik_migrate.convert.analysis import Analysis, FixtureCalls, analyse
from kwik_migrate.convert.config import Config
from kwik_migrate.convert.contexts import EVENT_HANDLER
from kwik_migrate.convert.manifest import Manifest
from kwik_migrate.convert.names import SESSION
from kwik_migrate.convert.pipeline import convert

from tests.conftest import write

from .conftest import FIXTURES, analyse_, analyse_backwards, check_invariants, last_call, project, roots_of
from .snippets import (
    HEADER,
    KWIK,
    LOAD,
    READ,
    ROUTE,
    assert_nothing_left,
    awaited,
    blocked,
    codes,
    converted_sources,
    copy_converted,
    names,
    source_analysis,
    text_at,
)

MANY = 300
SECONDS = 3.5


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


def test_a_question_for_a_coroutine_function_is_no_use(tmp_path: Path) -> None:
    """A function that is named only to ask what it is has no caller that could await it."""
    analysis = source_analysis(
        tmp_path, f"import inspect\n{LOAD}def f():\n    return inspect.iscoroutinefunction(load)\n"
    )
    assert names(analysis) == {"load"}
    assert codes(analysis) == []


def test_a_coroutine_in_a_thread(tmp_path: Path) -> None:
    """
    The call of the thread is replaced where its result is awaited or run, and converts nothing around it.

    One that uses a session has to be awaited where it starts, since others could use the session at the same time.
    """
    kwik, commit = f"asyncio.to_thread({KWIK.replace('(', ', ', 1)}", "asyncio.to_thread(session.commit)"
    source = f"@router.get('/')\nasync def f(session: Session):\n    await asyncio.gather({kwik}, {commit})\n"
    source += f"    job = {commit}\n    await job\n    return await {kwik}\n"
    analysis = source_analysis(tmp_path, source)
    assert [text_at(analysis, site) for site in analysis.offload_sites] == [kwik, kwik]
    assert blocked(analysis) == [(commit, "CV030"), (commit, "CV030")]
    assert (analysis.await_sites, names(analysis), codes(analysis)) == ({}, set(), [])


def test_a_thread_whose_result_goes_elsewhere(tmp_path: Path) -> None:
    """In its place, nothing in the function would await the coroutine: the next run would convert the function."""
    kwik, commit = f"asyncio.to_thread({KWIK.replace('(', ', ', 1)}", "asyncio.to_thread(session.commit)"
    source = f"def g():\n    return {kwik}\n@router.get('/')\nasync def f(session: Session):\n    return {commit}\n"
    analysis = source_analysis(tmp_path, source)
    assert (analysis.offload_sites, names(analysis)) == ({}, set())
    assert blocked(analysis) == [(kwik, "CV022"), (commit, "CV030")]
    assert all("it runs in a thread, where nothing awaits it" in entry.message for entry in analysis.entries)


def test_a_sync_session_that_only_a_thread_uses(tmp_path: Path) -> None:
    """Code that stays sync makes it, and nothing asks for an async one: it works in the thread as before."""
    made = "def f(engine):\n    s = create_session(engine)\n    return asyncio.to_thread(s.commit)\n"
    calls = "async def g(engine):\n    await f(engine)\n"
    analysis = source_analysis(tmp_path / "session", f"{made}{calls}")
    assert (names(analysis), analysis.factory_sites, blocked(analysis)) == (set(), {}, [])
    uses = "from app.kept import f\nasync def g(engine):\n    s = f(engine)\n    await asyncio.to_thread(s.commit)\n"
    kept = "def f(engine):\n    return create_session(engine)\n"
    analysis = source_analysis(tmp_path / "kept", uses, kept=kept)
    assert (analysis.offload_sites, analysis.factory_sites, blocked(analysis)) == ({}, {}, [])
    # a coroutine of kwik cannot use it there
    given = "crud_users.get, context=Context(session=s)"
    analysis = source_analysis(tmp_path / "kwik", f"{made.replace('s.commit', given)}{calls}")
    expected = [("create_session(engine)", "CV022"), (f"asyncio.to_thread({given})", "CV030")]
    assert blocked(analysis) == expected


def test_a_thread_that_may_get_a_sync_session(tmp_path: Path) -> None:
    """The object of either kind is reported where a thread gets it too."""
    call = "asyncio.to_thread(crud_users.get, context=Context(session=s))"
    route = "@router.get('/')\nasync def f(session: Session, ctx: Context):\n    "
    analysis = source_analysis(tmp_path, f"{route}s = session if ctx else Session(eng)\n    await {call}\n")
    assert blocked(analysis) == [("Context(session=s)", "CV022")]


def test_already_async_entry_seeds_helper(convert_roots: Path) -> None:
    """A function that is ``async def`` already leads to coroutines as a route does."""
    assert "app.already.helper" in analyse_(convert_roots).to_async


def test_external_override_reported(convert_roots: Path) -> None:
    """A method that a library calls stays sync and is reported."""
    assert any(e.code == "CV031" and "PasswordCheck.check" in e.message for e in analyse_(convert_roots).entries)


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


def test_a_thread_that_runs_a_decorated_function(tmp_path: Path) -> None:
    """A call in its place has to give the coroutine."""
    source = f"@deco\n{LOAD}async def main():\n    await asyncio.to_thread(load)\n"
    a = source_analysis(tmp_path, f"deco = made()\n{source}")
    assert (a.offload_sites, ("asyncio.to_thread(load)", "CV022") in blocked(a)) == ({}, True)
    a = source_analysis(tmp_path, f"def deco(fn):\n    return fn\n{source}")
    assert (len(a.offload_sites), blocked(a)) == (1, [])


@pytest.mark.parametrize(
    "call",
    [
        "asyncio.to_thread(use, {})",
        "asyncio.to_thread(use, session={})",
        "asyncio.to_thread(partial(use, {}))",
        "anyio.to_thread.run_sync(partial(use, session={}), limiter=None)",
        "asyncio.to_thread(partial(use, more=1), {})",
        "asyncio.to_thread(partial(use, session=1), session={})",
    ],
)
def test_what_a_thread_gives_to_its_function(tmp_path: Path, call: str) -> None:
    """The arguments are those of a call of the function."""
    untyped = "def use(session, more=0):\n    session.flush()\n"
    a = source_analysis(tmp_path, f"{untyped}async def f(s: Session):\n    await {call.format('s')}\n")
    assert blocked(a) == [("session.flush()", "CV022")]
    typed = "def use(session: Session, more=0):\n    session.flush()\n"
    a = source_analysis(tmp_path, f"{typed}async def f(s: Session):\n    await {call.format('Session(eng)')}\n")
    assert (a.to_async, list(a.pinned), a.blocked) == (frozenset(), ["app.m.use"], ())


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


def test_the_imports_of_a_converted_module(tmp_path: Path) -> None:
    """They come after those of ``__future__``, whatever is before these, or the module could not be compiled."""
    for start in ("# a comment\n", '"""A docstring."""\n\n# a comment\n', ""):
        source = f"{start}from __future__ import annotations\n{HEADER}{READ}{ROUTE}read(session)\n"
        write(tmp_path / "pyproject.toml", "")
        [code] = converted_sources(analyse_(tmp_path, project(tmp_path, {"src/app/m.py": source}))).values()
        compile(code, "m.py", "exec")


def test_code_that_is_async_already(tmp_path: Path) -> None:
    """What is awaited is left alone, and so is a coroutine that is passed on."""
    source = (
        f"async def load():\n    return await {KWIK}\n"
        "async def f(session: Session):\n    async with session.begin():\n        await session.flush()\n"
        "    return await asyncio.gather(load(), load())\n"
    )
    a = source_analysis(tmp_path, source)
    assert (a.to_async, a.await_sites, a.enter_sites, a.blocked, a.entries) == (frozenset(), {}, {}, (), ())


ADD = "async def add(session: Session, x=0):\n    session.add(x)\n"


@pytest.mark.parametrize(
    ("body", "sites", "left"),
    [
        ("add(session)", ["add(session)"], []),
        ("return add(session)", ["add(session)"], []),
        ("K().go()", ["K().go()"], []),
        ("[add(session, x) for x in 'ab']", ["add(session, x)"], []),
        # An ``await`` stands where one is allowed, and not on what something else runs or awaits.
        ("return lambda: add(session)", [], [("add(session)", "CV030")]),
        ("list(add(session, x) for x in 'ab')", [], [("add(session, x)", "CV034")]),
        ("asyncio.create_task(add(session))", [], []),
        ("job = add(session)\n    asyncio.ensure_future(job)", [], []),
        ("jobs = [add(session)]\n    jobs.append(add(session, 1))\n    asyncio.gather(*jobs)", [], []),
        ("job = add(session)\n    async def later():\n        await job\n    return later", [], []),
        ("job = add(session)\n    async def later():\n        await (job or made())\n    return later", [], []),
        ("job = add(session)\n    asyncio.run(job)\n    job = add(session, 1)\n    asyncio.run(job)", [], []),
        ("jobs = [add(session)]\n    for job in asyncio.as_completed(jobs):\n        asyncio.run(job)", [], []),
        ("jobs = [add(session)]\n    for job in jobs:\n        asyncio.create_task(job)", [], []),
        # Of a name with several values, it is not known which of them something else gets.
        (
            "job = add(session)\n    made(job)\n    job = add(session, 1)\n    asyncio.gather(job)",
            [],
            [("add(session)", "CV011"), ("add(session, 1)", "CV011")],
        ),
        ("asyncio.gather(*many())", ["many()"], []),
        ("jobs = many()\n    asyncio.gather(*jobs)", ["many()"], []),
        ("asyncio.wait(many())", ["many()"], []),
        ("jobs = many()\n    asyncio.wait(jobs)", ["many()"], []),
        ("asyncio.create_task(all_of(many()))", ["many()"], []),
        # An async generator that was one before is right wherever it is not read as a sync one.
        ("made(rows(session))", [], []),
    ],
)
def test_a_call_of_what_is_async_already(
    tmp_path: Path, body: str, sites: list[str], left: list[tuple[str, str]]
) -> None:
    """An earlier run may have converted it: a function that is converted now awaits it like one of this run."""
    source = f"{ADD}async def rows(s: Session):\n    yield 1\nclass K:\n    async def go(self): ...\n"
    source += "async def many(): ...\nasync def all_of(jobs):\n    await asyncio.gather(*jobs)\n"
    a = source_analysis(tmp_path, f"{source}{ROUTE}session.flush()\n    {body}\n")
    assert (names(a), awaited(a), blocked(a)) == ({"route"}, ["session.flush()", *sites], left)
    # Such a call alone converts nothing, and code that is a coroutine already is as its author wants it.
    a = source_analysis(tmp_path, f"{source}{ROUTE}{body}\n")
    assert (names(a), awaited(a), blocked(a)) == (set(), [], [])
    a = source_analysis(tmp_path, f"{source}async def f(session: Session):\n    await session.flush()\n    {body}\n")
    assert (names(a), awaited(a), blocked(a)) == (set(), [], [])


def test_the_session_of_a_call_of_what_is_async_already(tmp_path: Path) -> None:
    """The factory of a session that only such a call uses is rewritten, as for a function that is converted."""
    source = f"engine = create_engine(1)\n{ADD}{ROUTE}session.flush()\n    s = create_session(engine)\n    add(s)\n"
    a = source_analysis(tmp_path, source)
    assert [text_at(a, site) for site in a.factory_sites] == ["create_engine(1)", "create_session(engine)"]
    a = source_analysis(tmp_path, f"{ADD}{ROUTE}session.flush()\n    add(session if made() else Session(eng))\n")
    assert blocked(a) == [("session if made() else Session(eng)", "CV022")]


def test_a_coroutine_that_a_variable_holds(tmp_path: Path) -> None:
    """Async code that awaits it later is right as it is, once the function is a coroutine or the session async."""
    for held in ("load()", "session.scalar(1)"):
        source = f"{LOAD}async def f(session: Session):\n    job = {held}\n    other = load()\n    return await job\n"
        a = source_analysis(tmp_path, source)
        assert (awaited(a), a.blocked) == ([KWIK, "load()"], ())


@pytest.mark.parametrize("options", ["", ".execution_options(a=1)"])
def test_sync_code_on_an_object_whose_class_is_converted_already(tmp_path: Path, options: str) -> None:
    """The annotation of the class says that the session is async, also before anything calls the method."""
    repo = "class Repo:\n    def __init__(self, session: Session):\n        self.session = session\n"
    repo += f"    def go(self):\n        c = self.session.connection(){options}\n        c.execute(1)\n"
    first = source_analysis(tmp_path / "one", f"{repo}{ROUTE}Repo(session)\n    session.flush()\n")
    root = copy_converted(first, tmp_path / "two")
    path = root / "src/app/m.py"
    path.write_text(f"{path.read_text()}@router.get('/later')\ndef later(session: Session):\n    Repo(session).go()\n")
    a = analyse_(root)
    assert names(a) == {"Repo.go", "later"}
    assert awaited(a)[-2:] == ["c.execute(1)", "Repo(session).go()"]
    assert a.blocked == ()


def test_a_function_that_is_added_after_a_conversion(tmp_path: Path) -> None:
    """Its calls of what the first run converted are awaited in the second one."""
    first = source_analysis(tmp_path / "one", f"{READ}{ROUTE}read(session)\n")
    root = copy_converted(first, tmp_path / "two")
    path = root / "src/app/m.py"
    later = "from sqlalchemy.orm import Session\n"  # the first run took it away with its last use
    later += "@router.get('/later')\ndef later(session: Session):\n    session.flush()\n    return read(session)\n"
    path.write_text(f"{path.read_text()}{later}")
    a = analyse_(root)
    check_invariants(a)
    assert_nothing_left(a)
    assert (names(first), names(a)) == ({"read", "route"}, {"later"})
    assert (awaited(a), a.blocked) == (["session.flush()", "read(session)"], ())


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
    ("body", "entered", "await_sites"),
    [
        (
            "with create_engine(1).connect().execution_options(x=1) as c:\n        c.scalar(1)",
            ["create_engine(1).connect().execution_options(x=1)"],
            ["c.scalar(1)"],
        ),
        (
            "with create_engine(1).execution_options(x=1).connect() as c:\n        c.scalar(1)",
            ["create_engine(1).execution_options(x=1).connect()"],
            ["c.scalar(1)"],
        ),
        (
            "c = create_engine(1).connect().execution_options(x=1)\n    c.scalar(1)",
            [],
            ["create_engine(1).connect()", "create_engine(1).connect().execution_options(x=1)", "c.scalar(1)"],
        ),
    ],
)
def test_a_connection_with_options(tmp_path: Path, body: str, entered: list[str], await_sites: list[str]) -> None:
    """Options give the same engine or connection back. One that is awaited is open: ``async with`` cannot enter it."""
    a = source_analysis(tmp_path, f"{ROUTE}{body}\n")
    assert [text_at(a, site) for site in a.enter_sites] == entered
    assert (names(a), awaited(a), a.blocked) == ({"route"}, await_sites, ())
    after = (
        body.replace("with", "async with").replace("create_engine", "create_async_engine").replace("c.sc", "await c.sc")
    )
    if entered and body.index("exec") < body.index("connect()"):
        again = source_analysis(
            tmp_path, f"from kwik.database import create_async_engine\n{ROUTE.replace('def', 'async def')}{after}\n"
        )
        assert (awaited(again), again.blocked) == ([], ())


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
    assert factories(a) == ["create_engine(1)", "create_session_factory(engine)"]
    # A call of a session factory is not edited: what it calls is.
    assert [text_at(a, site) for site in a.maker_calls] == ["Local()"]


def test_a_factory_that_a_sync_root_shares(tmp_path: Path) -> None:
    """Async code wins: each function of the sync side that uses it needs one of its own."""
    kept = (
        "from app.m import Local, engine\ndef report():\n    with Local() as s:\n        s.flush()\n        s.flush()\n"
        "def other():\n    return helper()\ndef helper():\n    return Session(engine)\n"
    )
    a = source_analysis(tmp_path, USES_DB, kept=kept)
    assert names(a) == {"get_db", "route"}
    assert factories(a) == ["create_engine(1)", "create_session_factory(engine)"]
    assert codes(a) == ["CV020", "CV020"]
    assert [("app.kept.report" in e.message, "app.kept.helper" in e.message) for e in a.entries] == [
        (True, False),
        (False, True),
    ]
    assert all("sync engine or session of its own" in (e.fix or "") for e in a.entries)
    # A name that is passed on, as to ``Depends``, reads nothing.
    a = source_analysis(tmp_path, USES_DB, kept="from app.m import get_db\ndef report():\n    return Depends(get_db)\n")
    assert (names(a), a.entries) == ({"get_db", "route"}, ())


def test_a_factory_in_a_module_that_stays_sync(tmp_path: Path) -> None:
    """The setting covers it too, so what async code makes with it stays sync."""
    source = f"from app.kept import engine\n{ROUTE}return create_session(engine).scalar(1)\n"
    a = source_analysis(tmp_path, source, kept="engine = create_engine(1)\n")
    assert (a.to_async, factories(a), codes(a)) == (frozenset(), [], ["CV020"])
    assert a.entries[0].path.name == "kept.py"


def test_a_maker_on_the_side_of_a_sync_root(tmp_path: Path) -> None:
    """Its sessions stay sync for async code too, which is one finding."""
    source = f"def new() -> Session:\n    return create_session(1)\n{ROUTE}return new().scalar(1)\n"
    a = source_analysis(tmp_path, source, kept="from app.m import new\ndef report():\n    new().flush()\n")
    assert (a.to_async, factories(a), codes(a)) == (frozenset(), [], ["CV020"])
    assert blocked(a) == [("create_session(1)", "CV020"), ("new().scalar(1)", "CV020")]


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
            [("def work():", "CV030"), ("create_session(engine)", "CV030")],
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


OPENED = "engine = create_engine(1)\ndef opened(e) -> Session:\n    return create_session(e)\n"


@pytest.mark.parametrize(
    ("helpers", "script"),
    [
        ("", "opened(engine).flush()"),
        ("def again(e: sqlalchemy.Engine) -> Session:\n    return opened(e)\n", "again(engine).flush()"),
    ],
)
def test_a_factory_that_gets_its_engine_from_a_caller(tmp_path: Path, helpers: str, script: str) -> None:
    """It is rewritten with the engine, also when no async code uses the session: it can take no other."""
    source = f"{OPENED}{helpers}def script():\n    {script}\n{ROUTE}create_session(engine).flush()\n"
    a = source_analysis(tmp_path, source)
    assert factories(a) == ["create_engine(1)", "create_session(e)", "create_session(engine)"]
    assert blocked(a) == [(script, "CV022")]
    # Where it cannot be, it is reported.
    a = source_analysis(
        tmp_path, source.replace("return create_session(e)", "s = create_session(e)\n    s.flush()\n    return s")
    )
    assert ("create_session(e)", "CV022") in blocked(a)
    # The code that stays sync needs an engine of its own, which is one finding.
    kept = "from app.m import engine, opened\ndef report():\n    opened(engine)\n"
    a = source_analysis(tmp_path, f"{OPENED}{ROUTE}create_session(engine).flush()\n", kept=kept)
    assert (codes(a), a.entries[0].path.name) == (["CV020"], "kept.py")
    helper = "def helper(e):\n    e.dispose()\n"
    kept = "from app.m import engine, helper\ndef report():\n    helper(engine)\n"
    a = source_analysis(tmp_path, f"{OPENED}{helper}{ROUTE}create_session(engine).flush()\n", kept=kept)
    assert (codes(a), a.entries[0].path.name) == (["CV020"], "kept.py")


def test_a_caller_that_gives_an_async_engine_to_a_factory_that_stays_sync(tmp_path: Path) -> None:
    """Other code needs the sync session, so the caller is reported."""
    source = f"{OPENED}def script():\n    return opened(engine)\n{ROUTE}create_session(engine).flush()\n"
    a = source_analysis(tmp_path, source, kept="from app.m import opened\ndef report():\n    opened(eng)\n")
    assert factories(a) == ["create_engine(1)", "create_session(engine)"]
    assert blocked(a) == [("opened(engine)", "CV022")]


def test_the_factories_of_kwik_itself(tmp_path: Path) -> None:
    """A call of one is replaced by one of its async counterpart, so the source of the sync one stays as it is."""
    database = (
        "from sqlalchemy.orm import Session, sessionmaker\ndef create_engine(url): ...\n"
        "def create_session_factory(engine):\n    return sessionmaker(bind=engine)\n"
        "def create_session(engine) -> Session:\n    make = create_session_factory(engine)\n    return make()\n"
    )
    source = f"engine = create_engine(1)\n{ROUTE}create_session(engine).flush()\n"
    a = analyse_(tmp_path, project(tmp_path, {"src/kwik/database.py": database, "src/app/m.py": HEADER + source}))
    assert factories(a) == ["create_engine(1)", "create_session(engine)"]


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


@pytest.mark.parametrize("body", ["session.scalar(1)", "with session_scope(session=session) as s:\n        s.flush()"])
def test_a_test_is_no_reason_to_split(tmp_path: Path, body: str) -> None:
    """A test of code that stays sync has to use a sync session."""
    test = (
        "from app.m import read\nfrom sqlalchemy.orm import Session\ndef test_x(session: Session):\n    read(session)\n"
    )
    read = f"def read(session: Session):\n    {body}\n"
    files = {"tests/test_m.py": test, "src/app/m.py": HEADER + read, "src/app/kept.py": HEADER + KEPT_READ}
    write(tmp_path / "pyproject.toml", '[tool.kwik-migrate]\nkeep_sync = ["app.kept"]\n')
    a = analyse_(tmp_path, project(tmp_path, files))
    assert (a.to_async, a.split_needed, codes(a)) == (frozenset(), {}, ["CV054"])
    assert a.sync_tests == {"tests.test_m.test_x": ("app.m.read",)}


def test_a_test_of_code_that_both_sides_need(tmp_path: Path) -> None:
    """The code is reported, and the test says nothing more."""
    test = (
        "from app.m import read\nfrom sqlalchemy.orm import Session\ndef test_x(session: Session):\n    read(session)\n"
    )
    source = f"{HEADER}{READ}{ROUTE}return read(session)\n"
    files = {"tests/test_m.py": test, "src/app/m.py": source, "src/app/kept.py": HEADER + KEPT_READ}
    write(tmp_path / "pyproject.toml", '[tool.kwik-migrate]\nkeep_sync = ["app.kept"]\n')
    a = analyse_(tmp_path, project(tmp_path, files))
    assert (codes(a), a.sync_tests) == (["CV020"], {})


@pytest.mark.parametrize(
    ("code", "call", "is_reported"),
    [
        ("def helper(session: Session):\n    return read(session)\n", "helper(session)", True),
        (
            (
                "class K:\n    def __init__(self, session: Session):\n        self.session = session\n"
                "    @property\n    def x(self):\n        return read(self.session)\n"
            ),
            "K(session).x",
            True,
        ),
        ("def helper(session: Session):\n    return list(map(read, [session]))\n", "helper(session)", True),
        # Code that makes its own session has none of the test.
        ("from app.kept import report\n", "report()", False),
        ("from app.kept import other\n", "other()", False),
        (
            "from app.kept import new\ndef helper():\n    s = new()\n    return read(s)\n",
            "helper(), session.info",
            False,
        ),
    ],
)
def test_a_test_that_leads_to_code_that_stays_sync(tmp_path: Path, code: str, call: str, *, is_reported: bool) -> None:
    """What only a test gives an async session to is not split, and the test is reported."""
    imports = "\n".join(line for line in code.splitlines() if line.startswith("from"))
    code = "\n".join(line for line in code.splitlines() if not line.startswith("from"))
    test = (
        f"from app.m import *\nfrom sqlalchemy.orm import Session\ndef test_x(session: Session):\n    return {call}\n"
    )
    kept = f"{KEPT_READ}def new() -> Session:\n    return create_session(1)\ndef other():\n    read(made())\n"
    files = {
        "tests/test_m.py": test,
        "src/app/m.py": f"{HEADER}{READ}{imports}\n{code}\n",
        "src/app/kept.py": HEADER + kept,
    }
    write(tmp_path / "pyproject.toml", '[tool.kwik-migrate]\nkeep_sync = ["app.kept"]\n')
    a = analyse_(tmp_path, project(tmp_path, files))
    assert (a.to_async, a.split_needed) == (frozenset(), {})
    assert a.sync_tests == ({"tests.test_m.test_x": ("app.m.read",)} if is_reported else {})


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


LISTED_CRUD = "from kwik.crud import AutoCRUD\nclass Books(AutoCRUD):\n    list_allowed_fields = set()\n"


def test_a_forced_family_wins_over_what_stays_sync(tmp_path: Path) -> None:
    """Kwik awaits it, also in a module that stays sync; what it calls runs in the event loop, then."""
    kept = (
        f"{LISTED_CRUD}"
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


@pytest.mark.parametrize("base", ["_CRUDUsers", "type(crud_users)", "crud_users.__class__"])
@pytest.mark.parametrize(
    ("parameters", "is_reported"),
    [("*, user, roles", True), ("*, user, roles, context", False), ("*, user, **more", False)],
)
def test_a_parameter_added_by_an_override(tmp_path: Path, base: str, parameters: str, *, is_reported: bool) -> None:
    """2.0 passes it by name."""
    source = f"from kwik.crud.users import _CRUDUsers\nclass Users({base}):\n"
    a = source_analysis(tmp_path, f"{source}    def has_roles(self, {parameters}): ...\n")
    assert a.forced == {"app.m.Users.has_roles"}
    assert codes(a) == ["CV026"] * is_reported


KWIK_APP = "from kwik import Kwik\n"


@pytest.mark.parametrize(
    ("seed", "given", "name"),
    [
        ("def seed(session: Session, settings): ...\n", "seed", "seed"),
        ("def seed(session: Session, settings): session.add(settings)\n", "partial(seed)", "seed"),
        ("def make(x):\n    def seed(session, settings): ...\n    return seed\n", "make(1)", "make.<locals>.seed"),
        ("class Seeder:\n    def __call__(self, session, settings): ...\n", "Seeder()", "Seeder.__call__"),
        ("class App(Kwik): ...\ndef seed(session, settings): ...\n", "seed", "seed"),
    ],
)
def test_the_function_that_seeds_the_database(tmp_path: Path, seed: str, given: str, name: str) -> None:
    """It awaits nothing itself, but 2.0 awaits it, and refuses any other."""
    app = "App" if "App" in seed else "Kwik"
    a = source_analysis(tmp_path, f"{KWIK_APP}{seed}app = {app}(settings=1, api_router=router, seed_db={given})\n")
    assert (names(a), a.forced, codes(a)) == ({name}, {f"app.m.{name}"}, [])


def test_a_seed_that_sync_code_calls_too(tmp_path: Path) -> None:
    """It is converted all the same, and the other call is reported."""
    source = f"{KWIK_APP}def seed(session: Session, settings):\n    session.scalar(1)\n"
    source += "app = Kwik(settings=1, api_router=router, seed_db=seed)\ndef main():\n    seed(Session(eng), 1)\n"
    a = source_analysis(tmp_path, source)
    assert (names(a), blocked(a)) == ({"seed"}, [("seed(Session(eng), 1)", "CV022")])


@pytest.mark.parametrize(
    ("seed", "given"),
    [
        ("def seed(db, settings):\n    db.add(1)\n    db.flush()\n", "seed"),
        ("def seed(db, settings=None):\n    db.flush()\n", "seed"),
        ("def seed(db, settings, *, size=1):\n    db.flush()\n", "seed"),
        ("def seed(size, db, settings):\n    db.flush()\n", "partial(seed, 1)"),
        ("def seed(size, db, settings=None):\n    db.flush()\n", "partial(seed, 1)"),
        ("def seed(db, settings, size=1):\n    db.flush()\n", "partial(seed, size=2)"),
        ("class Seeder:\n    def run(self, a, db, settings=None):\n        db.flush()\n", "partial(Seeder().run, 1)"),
        ("def make(x):\n    def seed(db, settings):\n        db.flush()\n    return seed\n", "make(1)"),
        ("class Seeder:\n    def __call__(self, db, settings=None):\n        db.flush()\n", "Seeder()"),
        ("def fill(db):\n    db.flush()\ndef seed(session, settings):\n    fill(session)\n", "seed"),
    ],
)
def test_a_seed_whose_session_has_no_type(tmp_path: Path, seed: str, given: str) -> None:
    """Kwik gives it an async one: what is done with it has the finding of an object that nothing in sight types."""
    a = source_analysis(tmp_path, f"{KWIK_APP}{seed}app = Kwik(settings=1, api_router=router, seed_db={given})\n")
    assert (blocked(a), len(a.forced)) == ([("db.flush()", "CV022")], 1)
    assert "annotate the object with its async class" in (a.entries[0].fix or "")


@pytest.mark.parametrize(
    ("other", "given"),
    [
        ("def check(session: Session):\n    return partial(seed, session, None)\n", "seed"),
        ("app = 1\nrun = partial(seed, 1, 2)\n", "partial(seed)"),
    ],
)
def test_a_seed_that_other_code_fills(tmp_path: Path, other: str, given: str) -> None:
    """What a ``partial`` somewhere else gives it says nothing of the call of kwik."""
    seed = "def seed(db, settings=None):\n    db.flush()\n"
    a = source_analysis(tmp_path, f"{KWIK_APP}{seed}{other}app = Kwik(api_router=router, seed_db={given})\n")
    assert ("db.flush()", "CV022") in blocked(a)


@pytest.mark.parametrize("given", ["seed", "partial(seed)", "seed if made() else None"])
def test_a_seed_whose_settings_are_read(tmp_path: Path, given: str) -> None:
    """What kwik is given says which parameter gets the session, and not what a test makes of the function."""
    seed = "def seed(db, settings):\n    if settings.get('demo'):\n        db.flush()\n"
    test = "def check(session: Session):\n    return partial(seed, session)\n"
    a = source_analysis(tmp_path, f"{KWIK_APP}{seed}{test}app = Kwik(api_router=router, seed_db={given})\n")
    assert [text for text, _ in blocked(a) if "seed" not in text] == ["db.flush()"]


def test_a_seed_that_does_nothing_with_its_session(tmp_path: Path) -> None:
    """What it awaits on another object, or only adds, needs no finding."""
    seed = "def seed(db, settings):\n    db.add(1)\n    settings.flush()\n    made().flush()\n"
    a = source_analysis(tmp_path, f"{KWIK_APP}{seed}app = Kwik(settings=1, api_router=router, seed_db=seed)\n")
    assert (names(a), codes(a)) == ({"seed"}, [])


@pytest.mark.parametrize(
    ("seed", "code", "fix"),
    [
        ("def seed(session, settings):\n    yield 1\n", "CV031", "make it an `async def` function"),
        ("seed = lambda session, settings: None\n", "CV011", "give it an `async def` function"),
    ],
)
def test_a_seed_that_is_no_coroutine_function(tmp_path: Path, seed: str, code: str, fix: str) -> None:
    """There is one entry for it, with what 2.0 needs."""
    source_analysis(tmp_path, f"{KWIK_APP}{seed}app = Kwik(settings=1, api_router=router, seed_db=seed)\n")
    [entry] = convert(tmp_path, Config.load(tmp_path), Manifest.load()).entries
    assert (entry.code, fix in (entry.fix or "")) == (code, True), entry


MAKES = "    return Store(session)\napp = Kwik(settings=1, auth_session_store_factory=make)\n"


@pytest.mark.parametrize(
    ("source", "code"),
    [
        (f"def make(request, session: Session, settings):\n    session.scalar(1)\n{MAKES}", "CV021"),
        (f"def make(request, session, settings):\n    session.scalar(1)\n{MAKES}", "CV030"),
        (f"def make(request, session: Session, settings):\n    {KWIK}\n{MAKES}", "CV030"),
        (
            f"def make(x, request, session, settings):\n    {KWIK}\n{MAKES.replace('=make', '=partial(make, 1)')}",
            "CV030",
        ),
        (
            (
                f"def make(request, session: Session, settings):\n    {KWIK}\n    return Store(session)\n"
                "def setup(app):\n    app.state.auth_session_store_factory = make\n"
            ),
            "CV030",
        ),
    ],
)
def test_a_factory_of_stores(tmp_path: Path, source: str, code: str) -> None:
    """2.0 calls it with an async session and refuses a coroutine function: what has to be awaited goes elsewhere."""
    a = source_analysis(tmp_path, f"{KWIK_APP}from app.own import Store\n{source}", own="class Store: ...\n")
    assert (names(a), a.entries) == (set(), ())
    [entry] = convert(tmp_path, Config.load(tmp_path), Manifest.load()).entries
    assert (entry.code, entry.severity) == (code, "edit")
    assert "await it in the methods of the store, or in the lifespan of the application" in (entry.fix or "")


@pytest.mark.parametrize("start", ["on_engine_created(note)\n", "@on_engine_created\n"])
def test_a_callback_for_engines(tmp_path: Path, start: str) -> None:
    """2.0 refuses a coroutine function here too."""
    note = f"def note(engine):\n    {KWIK}\n"
    source = f"{start}{note}" if start.startswith("@") else f"{note}{start}"
    source_analysis(tmp_path, f"from kwik.database import on_engine_created\n{source}")
    [entry] = convert(tmp_path, Config.load(tmp_path), Manifest.load()).entries
    assert (entry.code, entry.fix) == ("CV030", "await it in the lifespan of the application")


def test_an_option_of_that_name_of_another_application(tmp_path: Path) -> None:
    """Only the class of kwik awaits what it is given."""
    source = "from fastapi import FastAPI\nclass App(FastAPI):\n    def __init__(self, seed_db): seed_db()\n"
    a = source_analysis(tmp_path, f"{source}def seed(): ...\napp = App(seed_db=seed)\n")
    assert (names(a), codes(a)) == (set(), [])


def test_a_generator_in_the_place_of_a_coroutine_is_not_forced(tmp_path: Path) -> None:
    """Nothing can await it once converted."""
    source = "from kwik.crud import AutoCRUD\nclass Books(AutoCRUD):\n    def get_multi(self, **_):\n        yield 1\n"
    assert source_analysis(tmp_path, source).forced == frozenset()


# -- functions that nothing calls ------------------------------------------------------------------------------


@pytest.mark.parametrize(
    ("source", "expected"),
    [
        (f"{LOAD}table = {{'a': load}}\n", ["CV022"]),
        (f"{LOAD}made(load)\nx = load\n", ["CV022"]),
        (f"{LOAD}made(load)\ntable = [load]\n", ["CV022", "CV022"]),
        (f"{LOAD}x = Depends(load)\n", []),
        # What calls it from there has to await it, although others do.
        (f"{LOAD}made(load)\ndef f():\n    load()\n", ["CV011"]),
        (f"{LOAD}table = [load]\ndef f():\n    load()\n", ["CV022"]),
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


def test_contextmanager_needs_a_sync_generator(tmp_path: Path) -> None:
    """A dependency that becomes an async generator cannot be used as a context manager, or be read by hand."""
    dep = "def dep():\n    yield crud_users.get(entity_id=1, context=None)\nx = Depends(dep)\n"
    a = source_analysis(
        tmp_path, f"{dep}def f():\n    with contextmanager(dep)() as y:\n        return y, next(dep())\n"
    )
    assert (names(a), blocked(a), codes(a)) == ({"dep"}, [("dep", "CV022"), ("dep()", "CV022")], ["CV022"])


def test_registrations_that_were_not_followed(tmp_path: Path) -> None:
    """Each is one entry to review, but for a lambda, which the report of the calls in it has."""
    lines = "router.add_api_route('/', unknown())\n" * 2 + "router.add_api_route('/', lambda: 1)\n"
    a = source_analysis(tmp_path, lines)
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
    assert "runner.script(load)" in fixes["m.py"]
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


KEEP = (
    "from kwik.runner import AsyncRunner\nfrom vendor import make\nrunner = AsyncRunner(make)\n"
    f"{TASKS}@queue.task\ndef keep(x):\n"
    "    with session_scope(session=create_session(create_engine(make()))) as s:\n        s.flush()\n"
)
WITH_RUNNER = {"pyproject.toml": '[tool.kwik-migrate]\nrunner = "app.m:runner"\n'}


def test_a_task_of_a_supported_shape(tmp_path: Path) -> None:
    """Its body becomes async, so what is in it is awaited; the function itself does not change."""
    a = analyse_(tmp_path, project(tmp_path, WITH_RUNNER | {"src/app/m.py": HEADER + KEEP}))
    check_invariants(a)
    assert (a.tasks["app.m.keep"].state, "app.m.keep" in a.to_async) == ("split", False)
    assert awaited(a) == [KWIK, "s.flush()"]
    assert {name.rpartition(".")[2] for name in a.factory_sites.values()} == {
        "session_scope",
        "create_session",
        "create_engine",
    }


def test_a_function_beside_a_task_that_calls_what_is_async_already(tmp_path: Path) -> None:
    """Only one in the task is converted for it, and no other one there: the earlier run left the whole task."""
    note, go = ADD.replace("def add", "def note"), "def go():\n            note(s)\n        go()\n"
    beside = f"def beside(s: Session):\n    if s:\n        {go}"
    other = "def other():\n            return plain()\n        other()\n"
    source = f"{HEADER}{note}def plain():\n    return 1\n{KEEP}        {go}        {other}{beside}"
    a = analyse_(tmp_path, project(tmp_path, WITH_RUNNER | {"src/app/m.py": source}))
    assert names(a) == {"load", "keep.<locals>.go"}
    assert awaited(a) == [KWIK, "s.flush()", "note(s)", "go()"]


def test_a_generator_in_a_function_of_a_task(tmp_path: Path) -> None:
    """What an earlier run converted is reported there as in the task itself, since nothing can await it."""
    lazy = "def lazy():\n            return list(note(s) for _ in 'ab')\n        lazy()\n"
    source = f"{HEADER}{ADD.replace('def add', 'def note')}{KEEP}        {lazy}"
    a = analyse_(tmp_path, project(tmp_path, WITH_RUNNER | {"src/app/m.py": source}))
    check_invariants(a)
    assert ("note(s)", "CV034") in blocked(a)


def test_a_task_that_calls_what_is_async_already(tmp_path: Path) -> None:
    """An earlier run converted it, as it does before there is a runner for the tasks."""
    files = {"src/app/m.py": f"{HEADER}{ADD.replace('def add', 'def note')}{KEEP}        note(s)\n"}
    a = analyse_(tmp_path / "with", project(tmp_path / "with", WITH_RUNNER | files))
    assert awaited(a) == [KWIK, "s.flush()", "note(s)"]
    a = analyse_(tmp_path / "without", project(tmp_path / "without", files))
    assert (awaited(a), codes(a)) == ([KWIK], [])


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
    first = analyse(symbols, roots_of(tmp_path, symbols), Config.load(tmp_path), symbols.manifest)
    assert not any(name.startswith("tests.test_m") for name in first.to_async)
    assert codes(first) == ["CV022"]

    bodies = [symbols.functions[f"tests.test_m.{name}"].node.body for name in ("helper", "test_a")]

    make = "tests.conftest.make"
    calls = dict.fromkeys(map(last_call, bodies), f"{make}.<locals>._make")
    fixtures = FixtureCalls(calls, given=frozenset({(make, f"{make}.<locals>._make")}))
    second = analyse(symbols, first.facts.roots, first.facts.config, symbols.manifest, fixtures)
    check_invariants(second)
    assert second.to_async - first.to_async == {"tests.test_m.helper", "tests.test_m.test_a"}
    assert first.to_async <= second.to_async
    assert (codes(second), second.await_sites.keys() > first.await_sites.keys()) == ([], True)


# -- every project ---------------------------------------------------------------------------------------------


PROJECTS = ("convert_celery", "convert_index", "convert_roots", "convert_sessions")


@pytest.mark.parametrize("name", PROJECTS)
def test_the_rewrite_can_rely_on_the_analysis(name: str) -> None:
    """The data is consistent, and the same whatever the order of the files; converted, there is nothing left."""
    a = analyse_(FIXTURES / name)
    check_invariants(a)
    assert_nothing_left(a)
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
        (
            (
                "class K:\n    def __init__(self, x):\n        self.db = x\n"
                "    @property\n    def x(self):\n        self.db.flush()\n"
            ),
            "K(session).x",
            {"K.x": ["self.db.flush()"]},
        ),
        (
            "class A:\n    def go(self, db): ...\nclass B(A):\n    def go(self, db):\n        db.flush()\n",
            "a: A = made()\n    a.go(session)",
            {"B.go": ["db.flush()"]},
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
    is_property = call == "K(session).x"
    for item in a.blocked:
        assert item.code == ("CV030" if is_property else "CV022")
        found.setdefault(item.holder.removeprefix("app.m."), []).append(text_at(a, item.site))
    assert found == uses
    assert codes(a) == ["CV022"] * (0 if is_property else len(uses))


# -- calls that are not proven ---------------------------------------------------------------------------------


def test_an_async_session_that_sync_code_gives_to_an_untyped_parameter(tmp_path: Path) -> None:
    """Neither the function that makes it nor the one that both sides need runs in the event loop as it is."""
    loose = "def loose(db):\n    db.flush()\ndef between(session: Session):\n    loose(session)\n"
    source = f"engine = create_engine(1)\n{loose}def script():\n    s = new()\n    between(s)\n"
    a = source_analysis(
        tmp_path, f"{source}def new() -> Session:\n    return create_session(engine)\n{ROUTE}new().flush()\n"
    )
    assert ("db.flush()", "CV022") in blocked(a)
    source = f"{loose}def shared(session: Session):\n    session.flush()\n"
    source += f"    def inner():\n        loose(session)\n    inner()\n{ROUTE}shared(session)\n"
    a = source_analysis(tmp_path, source, kept="from app.m import shared\ndef f():\n    shared(Session(eng))\n")
    assert list(a.split_needed) == ["app.m.shared"]
    assert ("db.flush()", "CV022") in blocked(a)


def test_calls_that_are_not_proven_are_callers(tmp_path: Path) -> None:
    """A function that is also named somewhere has callers then, so that place is only to be reviewed."""
    a = source_analysis(tmp_path, f"@wrap\n{LOAD}made(load)\ndef f():\n    load()\n")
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


# -- tests that stay sync --------------------------------------------------------------------------------------


UNITTEST = "import unittest\nclass TestX(unittest.TestCase):\n    def test_a(self):\n        {}\n"
IN_TESTS = (
    "import sqlalchemy\nfrom app.m import Local, app_load, read\nfrom sqlalchemy.orm import Session\n"
    "eng = sqlalchemy.create_engine('x')\n"
)
APP = f"{USES_DB}{READ}def app_load():\n    return {KWIK}\n{ROUTE}return read(session), app_load()\n"


@pytest.mark.parametrize(
    ("test", "name", "uses"),
    [
        (UNITTEST.format("app_load()"), "TestX.test_a", ("app.m.app_load",)),
        (UNITTEST.format("read(Session(eng))"), "TestX.test_a", ("app.m.read",)),
        (UNITTEST.format("Local().flush()"), "TestX.test_a", ("app.m.Local", "sqlalchemy.orm.sessionmaker")),
        ("def test_a():\n    read(Session(eng))\n", "test_a", ("app.m.read",)),
        (
            "def helper(s):\n    return read(s)\ndef test_a(sync_session):\n    read(sync_session)\n",
            "test_a",
            ("app.m.read",),
        ),
        ("app_load()\ndef test_a(): ...\n", "", ("app.m.app_load",)),
    ],
)
def test_a_test_does_not_keep_the_application_sync(tmp_path: Path, test: str, name: str, uses: tuple[str, ...]) -> None:
    """The application is converted as if the test were not there, and the test is reported."""
    files = {"src/app/m.py": HEADER + APP, "tests/test_m.py": IN_TESTS + test}
    a = analyse_(tmp_path, project(tmp_path, files))
    check_invariants(a)
    alone = source_analysis(tmp_path / "alone", APP)
    assert {name for name in a.to_async if name.startswith("app.")} == alone.to_async
    assert a.factory_sites == alone.factory_sites
    assert a.sync_tests == {f"tests.test_m.{name}".removesuffix("."): uses}
    [entry] = a.entries
    assert (entry.code, entry.family, entry.path.name) == ("CV054", "test", "test_m.py")


def in_tests(tmp_path: Path, app: str, test: str) -> Analysis:
    """Analyse an application with one module of tests."""
    a = analyse_(tmp_path, project(tmp_path, {"src/app/m.py": HEADER + app, "tests/test_m.py": IN_TESTS + test}))
    check_invariants(a)
    assert_nothing_left(a)
    return a


@pytest.mark.parametrize(
    "use",
    [
        "pool.submit({}, session)",
        "threading.Thread(target={}, args=[session]).start()",
        "list(map({}, [session]))",
        "sorted([session], key={})",
        "event.listen(session, 'before_flush', {})",
        "session.run_sync({})",
        "session.run_sync(partial({}))",
        "session.run_sync(lambda s: {}(s))",
    ],
)
def test_a_callback_in_a_test_does_not_keep_the_application_sync(tmp_path: Path, use: str) -> None:
    """What calls it there does not await it: that is a finding of the test."""
    imports = "import threading\nfrom functools import partial\nfrom sqlalchemy import event\n"
    a = in_tests(tmp_path, APP, f"{imports}def test_a(session: Session, pool):\n    {use.format('read')}\n")
    assert {name for name in a.to_async if name.startswith("app.")} == source_analysis(tmp_path / "alone", APP).to_async
    assert a.sync_tests == {"tests.test_m.test_a": ("app.m.read",)}
    assert [(entry.code, entry.path.name) for entry in a.entries] == [("CV054", "test_m.py")]
    assert "await" in (a.entries[0].fix or "")
    # A function of the tests is a callback as any other.
    own = f"def own(s: Session):\n    app_load()\ndef test_a(session: Session, pool):\n    {use.format('own')}\n"
    a = in_tests(tmp_path, APP, imports + own)
    assert ("tests.test_m.own" in a.sync_only) == ("lambda" not in use)


@pytest.mark.parametrize(
    "fake",
    [
        "class Fake(A, Hook):\n    def go(self): ...\n",
        "class Fake(A):\n    @property\n    def go(self): ...\n",
        "class Fake(A):\n    def go(self):\n        yield 1\n",
        "class Fake(A):\n    def go(self, s: Session = Depends(new)):\n        yield 1\n",
        "class Fake(A, unittest.TestCase):\n    def go(self): ...\n",
    ],
)
def test_a_fake_in_a_test_does_not_keep_the_application_sync(tmp_path: Path, fake: str) -> None:
    """The methods of the application are converted, and the fake that cannot be is reported."""
    app = f"{FAMILY}{CALLS_IT}def new():\n    return Local()\n"
    test = (
        f"import unittest\nfrom fastapi import Depends\nfrom app.m import A, new\nfrom vendor import Hook\n"
        f"{fake}class Plain(A):\n    def go(self): ...\n"
    )
    a = in_tests(tmp_path, f"{APP}{app}", test)
    assert {"app.m.A.go", "app.m.B.go", "app.m.C.go", "app.m.f", "tests.test_m.Plain.go"} <= a.to_async
    assert a.sync_tests == {"tests.test_m.Fake.go": ("app.m.A.go",)}
    assert codes(a) == ["CV054"]
    # It is one more member when the application itself keeps the family sync.
    a = in_tests(tmp_path, f"{APP}{app}class D(A):\n    def go(self):\n        yield 1\n", test)
    assert not any(name.endswith(".go") for name in a.to_async)
    assert codes(a) == ["CV022"]


def test_a_fake_that_uses_its_session(tmp_path: Path) -> None:
    """That is a part of the same finding: once it is a coroutine, it can await."""
    app = (
        "class Repo:\n    def __init__(self, session: Session):\n        self.session = session\n"
        f"    def go(self):\n        self.session.flush()\n{ROUTE}Repo(session).go()\n"
    )
    fake = "class Fake(Repo, Hook):\n    def go(self):\n        self.session.flush()\n"
    test = f"{fake}def test_a(session: Session):\n    Fake(session).go()\n"
    a = in_tests(tmp_path, f"{APP}{app}", f"from app.m import Repo\nfrom vendor import Hook\n{test}")
    assert codes(a) == ["CV054"]
    assert a.split_needed == {}
    assert a.sync_tests == {"tests.test_m.Fake.go": ("app.m.Repo.go",)}


def test_a_script_among_the_tests(tmp_path: Path) -> None:
    """It is started as any other script, and is no test to make async."""
    script = "def main():\n    app_load()\nif __name__ == '__main__':\n    main()\n"
    a = in_tests(tmp_path, APP, script)
    [entry] = a.entries
    assert (entry.code, "call `runner.script(main)` in its place" in (entry.fix or "")) == ("CV022", True)
    assert a.sync_tests == {}
    # Other code of the module is that of the tests.
    assert codes(in_tests(tmp_path, APP, script.replace("if __name__ == '__main__':", "if made():"))) == ["CV054"]


def test_a_fake_of_what_kwik_awaits(tmp_path: Path) -> None:
    """The method of the application is forced all the same."""
    app = f"{LISTED_CRUD}    def get_multi(self, **_): ...\n"
    a = in_tests(
        tmp_path,
        APP + app,
        "from app.m import Books\nclass F(Books):\n    def get_multi(self, **_):\n        yield 1\n",
    )
    assert a.forced == {"app.m.Books.get_multi"}
    assert [(entry.code, entry.path.name) for entry in a.entries] == [("CV031", "test_m.py")]


def test_a_test_with_a_session_for_code_that_has_a_sync_one_too(tmp_path: Path) -> None:
    """That one of the sessions there is sync for certain does not make the other one right."""
    app = f"{READ}def both(session: Session):\n    for s in [session, Session(eng)]:\n        s.flush()\n"
    write(tmp_path / "pyproject.toml", '[tool.kwik-migrate]\nkeep_sync = ["app.kept"]\n')
    files = {
        "src/app/m.py": HEADER + app,
        "src/app/kept.py": "from app.m import both\ndef report(session):\n    both(session)\n",
        "tests/test_m.py": "from app.m import both\nfrom sqlalchemy.orm import Session\n"
        "async def test_a(session: Session):\n    both(session)\n",
    }
    a = analyse_(tmp_path, project(tmp_path, files))
    assert (a.to_async, codes(a)) == (frozenset(), ["CV054"])
    # So does a closure of the function that uses it.
    inner = "def both(session: Session):\n    def inner():\n        session.flush()\n    return inner\n"
    files["src/app/m.py"] = HEADER + inner
    files["tests/test_m.py"] = files["tests/test_m.py"].replace("both(session)\n", "both(session)()\n")
    a = analyse_(tmp_path, project(tmp_path, files))
    assert (a.to_async, codes(a)) == (frozenset(), ["CV054"])


@pytest.mark.parametrize(
    ("app", "test", "expected"),
    [
        ("Box(session=session)", "Box(session=Session(eng))", ("session",)),
        ("Box(session=Session(eng))", "Box(session=session)", None),
        # Only the tests say what the application does with it.
        ("made()", "Box(session=session)", ("session",)),
        ("made()", "Box(session=Session(eng))", None),
        ("made()", "made()", None),
    ],
)
def test_the_objects_that_tests_make_of_a_class(
    tmp_path: Path, app: str, test: str, expected: tuple[str, ...] | None
) -> None:
    """They do not decide on its annotations when the application makes some."""
    source = f"{APP}class Box(BaseModel):\n    session: Session\n{ROUTE}session.flush()\n    {app}\n"
    body = f"from app.m import Box\nasync def test_a(session: Session):\n    await session.flush()\n    {test}\n"
    a = in_tests(tmp_path, source, body)
    assert a.retyped_attributes.get("app.m.Box") == expected
    # The model checks what it is given, so a test with a sync session fails; a dataclass does not.
    is_refused = expected is not None and "eng" in test
    assert codes(a) == ["CV054"] * is_refused
    assert blocked(a) == [(test, "CV054")] * is_refused
    plain = source.replace("class Box(BaseModel)", "@dataclass\nclass Box")
    a = in_tests(tmp_path, f"from dataclasses import dataclass\n{plain}", body)
    assert (a.retyped_attributes.get("app.m.Box"), a.blocked) == (expected, ())


def test_an_object_that_a_function_of_the_application_makes_for_a_test(tmp_path: Path) -> None:
    """The model checks the sync session of the test there as well, though no code of the application is in the way."""
    source = f"{APP}class Box(BaseModel):\n    session: Session\n"
    source += "def box(session: Session):\n    return Box(session=session)\n"
    source += f"{ROUTE}box(session).session.flush()\n"
    a = in_tests(tmp_path, source, "from app.m import box\ndef test_a():\n    box(Session(eng))\n")
    assert (a.retyped_attributes, codes(a)) == ({"app.m.Box": ("session",)}, ["CV054"])


def test_many_calls_of_a_method_with_many_in_its_place(tmp_path: Path) -> None:
    """What makes no object is not read for the annotations, or each call would be read for each of the methods."""
    source = "class Base:\n    def run(self, x):\n        return x\n"
    for n in range(MANY):
        source += f"class K{n}(Base):\n    def run(self, x):\n        return str(x)\n"
        source += f"def use{n}(b: Base):\n    b.run({n})\n"
    symbols = project(tmp_path, {"src/app/m.py": HEADER + source, "pyproject.toml": ""})
    roots = roots_of(tmp_path, symbols)
    start = time.process_time()
    analyse(symbols, roots, Config.load(tmp_path), symbols.manifest)
    assert time.process_time() - start < SECONDS


def test_a_module_of_tests_that_stays_sync_by_the_setting(tmp_path: Path) -> None:
    """The setting covers the tests, and not what they call."""
    write(tmp_path / "pyproject.toml", '[tool.kwik-migrate]\nkeep_sync = ["tests.test_m"]\n')
    a = in_tests(tmp_path, APP, "read(None)\ndef test_a():\n    app_load()\n")
    assert {"app.m.read", "app.m.app_load"} <= a.to_async
    assert set(codes(a)) == {"CV054"}


def test_a_test_of_code_that_nothing_converts(tmp_path: Path) -> None:
    """There is nothing to say of a test with a sync session then."""
    files = {
        "src/app/m.py": HEADER + READ,
        "tests/test_m.py": "from app.m import read\ndef test_a(sync_session):\n    read(sync_session)\n",
    }
    a = analyse_(tmp_path, project(tmp_path, files))
    assert (a.to_async, a.sync_tests, a.entries) == (frozenset(), {}, ())


def test_a_sync_test_and_an_async_one(tmp_path: Path) -> None:
    """A call with a sync session is left alone also in a test that is converted."""
    test = "def test_a(session: Session):\n    session.flush()\n    read(Session(eng))\n    read(session)\n"
    a = analyse_(tmp_path, project(tmp_path, {"src/app/m.py": HEADER + APP, "tests/test_m.py": IN_TESTS + test}))
    assert "tests.test_m.test_a" in a.to_async
    assert [text for text in awaited(a) if "read" in text] == ["read(session)", "read(session)"]
    assert [item for item in blocked(a) if item[1] == "CV054"] == [("read(Session(eng))", "CV054")]


# -- entry points ----------------------------------------------------------------------------------------------


@pytest.mark.parametrize(
    "table", ["project.scripts", "project.gui-scripts", 'project.entry-points."some.group"', "project.entry-points.x"]
)
def test_an_entry_point_is_a_sync_caller(tmp_path: Path, table: str) -> None:
    """What installs the project calls the function without awaiting it."""
    write(tmp_path / "pyproject.toml", f'[{table}]\nrun = "app:start"\nother = "app.m:load"\nnone = "vendor:x"\n')
    source = f"{LOAD}def start():\n    load()\ndef unused():\n    load()\n"
    files = {"src/app/__init__.py": "from app.m import start\n", "src/app/m.py": HEADER + source}
    a = analyse_(tmp_path, project(tmp_path, files))
    assert [(e.code, (e.fix or "").partition("there that returns ")[2]) for e in a.entries] == [
        ("CV022", "`runner.run(load)`"),
        ("CV022", "`runner.run(start)`"),
    ]
    assert a.uncalled == ("app.m.unused",)
    assert names(a) == {"load", "start", "unused"}


# -- one cause, one entry --------------------------------------------------------------------------------------


def test_the_closures_of_a_task_are_left_with_it(tmp_path: Path) -> None:
    """They are a part of its source, which does not change."""
    source = (
        f"{TASKS}@queue.task\ndef nested():\n    engine = create_engine(1)\n    async def body():\n"
        "        with session_scope(session=create_session(engine)) as s:\n            s.flush()\n        load()\n"
        "        await asyncio.to_thread(load)\n    def local():\n        load()\n        return [load]\n"
        "    local()\n    asyncio.run(body())\n"
    )
    a = source_analysis(tmp_path, source)
    assert (names(a), a.factory_sites, a.enter_sites, a.offload_sites, a.entries) == ({"load"}, {}, {}, {}, ())
    assert awaited(a) == [KWIK]
    assert {code for _, code in blocked(a)} == {None}
    # Not even a factory in one that is ``async def``, with an engine that becomes async for others.
    shared = f"engine = create_engine(1)\n{source.replace('    engine = create_engine(1)', '    made()')}"
    a = source_analysis(tmp_path, f"{shared}{ROUTE}create_session(engine).flush()\n")
    assert factories(a) == ["create_engine(1)", "create_session(engine)"]
    assert {site.line for site in a.factory_sites} == {
        source_line(a, "engine = create_engine(1)"),
        source_line(a, "create_session(engine).flush()"),
    }


HOOK = "class Own(Hook):\n    def go(self, session: Session):\n        return first(session)\n"
HELPERS = f"def first(s: Session):\n    return second(s)\ndef second(s: Session):\n    return {KWIK}\n"


def test_an_external_override_and_its_helpers(tmp_path: Path) -> None:
    """The helpers that only it leads to are one finding with it."""
    a = source_analysis(tmp_path, HOOK + HELPERS)
    assert codes(a) == ["CV031"]
    assert all(name in a.entries[0].message for name in ("app.m.Own.go", "app.m.second", "AutoCRUD.get"))
    assert blocked(a) == [(KWIK, "CV031")]
    # A helper of both sides is split, and the method still has to reach the coroutine in another way.
    a = source_analysis(tmp_path, f"{HOOK}{HELPERS}{ROUTE}return first(session)\n")
    assert codes(a) == ["CV031", "CV020", "CV020"]
    assert all(name in a.entries[0].message for name in ("app.m.Own.go", "app.m.first", "AutoCRUD.get"))
    # So has a helper of another method, which would not know which of them to name.
    a = source_analysis(tmp_path, f"{HOOK}{HOOK.replace('Own', 'Two')}{HELPERS}")
    assert codes(a) == ["CV031", "CV031", "CV022"]


OWN = "class Own(Hook):\n    def check(self):\n        return {}\n"


@pytest.mark.parametrize(
    ("body", "helpers", "path", "left"),
    [
        ("self._one()", {"_one": KWIK}, ["_one"], 1),
        ("self._one() + self._two()", {"_one": KWIK, "_two": KWIK}, ["_one", "_two"], 2),
        ("self._one()", {"_one": "self._two()", "_two": KWIK}, ["_one", "_two"], 1),
        (f"self._one() + {KWIK}", {"_one": KWIK}, ["_one"], 2),
        # To name one is to use it: nothing else knows of it.
        ("[read() for read in (self._one, self._two)]", {"_one": KWIK, "_two": "1"}, ["_one"], 1),
        ("list(map(self._one, 'ab'))", {"_one": KWIK}, ["_one"], 1),
        ("sorted('ab', key=self._one)", {"_one": "self._two", "_two": KWIK}, ["_one", "_two"], 1),
        ("made(self._one)", {"_one": KWIK}, ["_one"], 1),
    ],
)
def test_the_private_methods_of_an_external_override(
    tmp_path: Path, body: str, helpers: dict[str, str], path: list[str], left: int
) -> None:
    """They are helpers of the method that calls them, which is the one that the library calls."""
    methods = "".join(f"    def {name}(self):\n        return {code}\n" for name, code in helpers.items())
    a = source_analysis(tmp_path, f"{LOAD}{OWN.format(body)}{methods}")
    [entry] = a.entries
    assert (entry.code, "`app.m.Own.check` is called by a library" in entry.message) == ("CV031", True)
    assert f"through {', '.join(f'`app.m.Own.{name}`' for name in path)}" in entry.message
    assert "AutoCRUD.get`" in entry.message
    assert [code for _, code in blocked(a)] == ["CV031"] * left
    assert names(a) == {"load"}


def test_a_private_method_of_two_external_overrides(tmp_path: Path) -> None:
    """Each of them reaches the coroutine, and the helper has nothing to add to that."""
    more = OWN.replace("check", "more").removeprefix("class Own(Hook):\n").format("self._one()")
    source = f"{OWN.format('self._one()')}{more}    def _one(self):\n        return {KWIK}\n"
    a = source_analysis(tmp_path, source)
    assert codes(a) == ["CV031", "CV031"]
    for name, entry in zip(("check", "more"), a.entries, strict=True):
        assert f"`app.m.Own.{name}` is called by a library" in entry.message
        assert "through `app.m.Own._one`" in entry.message
    assert [item.entry for item in a.blocked] == [a.entries[0]]


@pytest.mark.parametrize(
    ("methods", "roots"),
    [
        ("    def _one(self):\n        return load()\n", ["_one"]),
        ("    def _one(self):\n        return self._one()\n", ["_one"]),
        (
            "    def _one(self):\n        return self._two()\n    def _two(self):\n        self._one()\n",
            ["_one", "_two"],
        ),
        ("    def __call__(self):\n        return self._one()\n    def _one(self): ...\n", ["__call__"]),
        ("    def _one(self):\n        return self._two()\n    def _two(self): ...\n", ["_one"]),
        (
            (
                "    def go(self):\n        def inner():\n            return self._one()\n        return inner()\n"
                "    def _one(self): ...\n"
            ),
            ["go"],
        ),
        ("    def go(self):\n        return super()._one()\n    def _one(self): ...\n", ["_one", "go"]),
        ("    def go(self):\n        return 1\n    def other(self):\n        return self.go()\n", ["go", "other"]),
        # Python, or the library, calls a special method whatever else does.
        ("    def go(self):\n        return self.__enter__()\n    def __enter__(self): ...\n", ["__enter__", "go"]),
        # What takes the place of a helper is one, and a method of another class is none.
        (
            (
                "    def go(self):\n        return self._one()\n    def _one(self): ...\nclass More(Own):\n"
                "    def _one(self): ...\n"
            ),
            ["go"],
        ),
        ("    def go(self):\n        return Two()._two()\nclass Two(Hook):\n    def _two(self): ...\n", ["_two", "go"]),
    ],
)
def test_the_methods_that_a_library_may_call(tmp_path: Path, methods: str, roots: list[str]) -> None:
    """A private one that no other method leads to is one of its hooks."""
    a = source_analysis(tmp_path, f"{LOAD}class Own(Hook):\n{methods}def f():\n    Own()._one()\n")
    assert sorted(name.rpartition(".")[2] for name in a.facts.kept) == roots


def test_an_external_override_that_reaches_no_coroutine(tmp_path: Path) -> None:
    """What only a test gives an async session keeps the sync one of the method: there is nothing to say of it."""
    app = f"{READ}class Own(Hook):\n    def check(self, session: Session):\n        return read(session)\n"
    a = in_tests(
        tmp_path,
        f"{ENGINE}{LOAD.replace('load', 'app_load')}{app}",
        "def test_a(session: Session):\n    read(session)\n",
    )
    assert codes(a) == ["CV054"]


def test_the_closure_that_a_function_returns(tmp_path: Path) -> None:
    """It is no root of its own: what calls the function gets it, and awaits what it gives."""
    a = source_analysis(tmp_path, f"def make():\n    def inner():\n        return {KWIK}\n    return inner\n")
    [entry] = a.entries
    assert (entry.code, entry.line) == ("CV022", source_line(a, "return inner"))
    assert "async_roots" not in (entry.fix or "")
    assert "`app.m.make`" in (entry.fix or "")


@pytest.mark.parametrize("body", ["        yield 1\n", "        return 1\n"])
def test_what_kwik_awaits_and_cannot_be_a_coroutine(tmp_path: Path, body: str) -> None:
    """A generator or a property in the place of a coroutine of kwik has to change by hand."""
    mark = "" if "yield" in body else "    @property\n"
    source = f"{LISTED_CRUD}{mark}    def get_multi(self):\n{body}"
    a = source_analysis(tmp_path, source)
    assert (a.forced, codes(a)) == (frozenset(), ["CV031"])
    assert "app.m.Books.get_multi" in a.entries[0].message
    assert "AutoCRUD.get_multi" in a.entries[0].message


@pytest.mark.parametrize(
    "use",
    [
        "Base.metadata.create_all(engine)",
        "Base.metadata.drop_all(bind=engine)",
        "sqlalchemy.inspect(engine)",
        "MigrationContext.configure(session.connection())",
        "MigrationContext.configure(engine.connect())",
        "Base.metadata.reflect(engine)",
        "sqlalchemy.MetaData().reflect(bind=engine)",
        "sqlalchemy.Table('x', Base.metadata, autoload_with=engine)",
        "sqlalchemy.Table('x', Base.metadata, autoload_with=session.connection())",
        # in a thread, which the engine that becomes async cannot be used in either
        "asyncio.to_thread(Base.metadata.create_all, engine)",
        "asyncio.to_thread(partial(Base.metadata.create_all, bind=engine))",
        "made.submit(Base.metadata.create_all, engine)",
        "threading.Thread(target=Base.metadata.create_all, args=(engine,))",
        "threading.Thread(target=Base.metadata.create_all, kwargs={'bind': engine})",
        "threading.Timer(3, Base.metadata.create_all, [engine])",
    ],
)
def test_a_function_that_needs_a_sync_object(tmp_path: Path, use: str) -> None:
    """What becomes async cannot be given to it: ``run_sync`` gives it the sync one."""
    source = (
        "import threading\nfrom alembic.migration import MigrationContext\nfrom app.models import Base\n"
        f"engine = create_engine(1)\n{ROUTE}create_session(engine).flush()\n    {use}\n"
    )
    a = source_analysis(tmp_path, source)
    assert blocked(a) == [(use, "CV030")]
    assert "run_sync" in (a.blocked[0].fix or "")
    a = source_analysis(tmp_path, f"class Row: ...\n{ROUTE}session.flush()\n    sqlalchemy.inspect(Row)\n")
    assert blocked(a) == []


ALEMBIC = (
    "from alembic import command\nfrom alembic.config import Config\ncfg = Config('alembic.ini')\n"
    "class Row:\n    attributes = {}\nengine = create_engine(1)\n"
)


@pytest.mark.parametrize(
    ("body", "holder"),
    [
        ("cfg.attributes['connection'] = session.connection()", "(await session.connection())"),
        ("own = made()\n    own.attributes['connection'] = session.connection()", "(await session.connection())"),
        ("with engine.begin() as conn:\n        cfg.attributes['connection'] = conn", "conn"),
        ("cfg.attributes['connection'] = engine", "connection"),
    ],
)
def test_a_connection_for_a_command_of_alembic(tmp_path: Path, body: str, holder: str) -> None:
    """The `env.py` that the command runs needs the sync one: the function that `run_sync` calls has to set it."""
    a = source_analysis(tmp_path, f"{ALEMBIC}{ROUTE}create_session(engine).flush()\n    {body}\n")
    [item] = a.blocked
    assert (text_at(a, item.site), item.code, item.target) == (
        f"{'own' if 'own' in body else 'cfg'}.attributes['connection']",
        "CV030",
        "attributes",
    )
    assert item.reason == "it needs a sync engine, connection or session, and gets an async one"
    assert item.fix == (
        "set it in a function that gets the sync connection and runs the command of Alembic too, and have `run_sync` "
        f"call that: `await {holder}.run_sync(...)`"
    )


@pytest.mark.parametrize(
    "body",
    [
        "def up(conn):\n        cfg.attributes['connection'] = conn\n    session.connection().run_sync(up)",
        "cfg.attributes['connection'] = eng.connect()",
        "cfg.attributes['name'] = session.connection()",
        "Row().attributes['connection'] = session.connection()",
        "cfg.attributes['connection'] = None",
    ],
)
def test_attributes_that_are_right(tmp_path: Path, body: str) -> None:
    """Nothing is said of a sync connection, as the function that `run_sync` calls gets one, and of other objects."""
    a = source_analysis(tmp_path, f"{ALEMBIC}{ROUTE}create_session(engine).flush()\n    {body}\n")
    assert blocked(a) == []


@pytest.mark.parametrize(
    ("made", "use"),
    [
        ("Session(engine)", "Session"),
        ("Session(bind=engine)", "Session"),
        ("sessionmaker(engine)", "sessionmaker"),
        ("sessionmaker(bind=engine)", "sessionmaker"),
        ("sessionmaker[Session](bind=engine)", "sessionmaker"),
        ("Own(engine)", "Own"),
    ],
)
def test_a_session_made_by_hand_of_an_engine_that_becomes_async(tmp_path: Path, made: str, use: str) -> None:
    """It stays sync, so it needs an engine of its own or an async factory."""
    source = (
        f"from sqlalchemy.orm import sessionmaker\nclass Own(Session): ...\nengine = create_engine(1)\nx = {made}\n"
    )
    a = source_analysis(tmp_path, source)
    assert (a.blocked, a.factory_sites) == ((), {})
    a = source_analysis(tmp_path, f"{source}{ROUTE}create_session(engine).flush()\n")
    [item] = a.blocked
    assert (text_at(a, item.site), item.code, item.target) == (made, "CV030", use)
    assert "async_sessionmaker" in (item.fix or "")
    assert "kwik.database.create_async_session_factory" in (item.fix or "")
    assert (
        blocked(source_analysis(tmp_path, f"{source.replace('create_engine(1)', 'eng')}{ROUTE}session.flush()\n")) == []
    )


@pytest.mark.parametrize(
    ("body", "left"),
    [
        ("up(session.connection())", ["up(session.connection())"]),
        ("up(conn=session.connection())", ["up(conn=session.connection())"]),
        ("conn = session.connection()\n    up(conn)", ["up(conn)"]),
        ("with engine.begin() as conn:\n        up(conn)", ["up(conn)"]),
        ("K(session.connection())", ["K(session.connection())"]),
        # The source does not have the call of what is passed on: the place is where its name is.
        ("partial(up, session.connection())()", ["up"]),
        ("run = partial(partial(up), conn=session.connection())\n    run()", ["up"]),
        ("list(map(up, [session.connection()]))", ["up"]),
        ("session.connection().run_sync(partial(up))", []),
        ("session.connection().run_sync(up)", []),
        ("up(eng.connect())", []),
        ("up(made())", []),
    ],
)
def test_an_async_connection_given_to_code_on_a_sync_one(tmp_path: Path, body: str, left: list[str]) -> None:
    """The function is left alone, and the call has to go through ``run_sync``."""
    source = (
        "engine = create_engine(1)\ndef up(conn: sqlalchemy.Connection):\n    conn.execute(1)\n"
        "class K:\n    def __init__(self, conn: sqlalchemy.Connection): ...\n"
    )
    a = source_analysis(tmp_path, f"{source}{ROUTE}create_session(engine).flush()\n    {body}\n")
    # What the function itself does with the connection is not reported.
    found = [item for item in a.blocked if item.code is not None]
    assert [(text_at(a, item.site), item.code) for item in found] == [(text, "CV030") for text in left]
    assert all("run_sync" in (item.fix or "") for item in found)
    assert "app.m.up" in a.excluded


MIXED = (
    "engine = create_engine(1)\ndef legacy() -> Session:\n    return Session(eng)\n"
    "def make() -> Session:\n    return create_session(engine)\n"
)


@pytest.mark.parametrize(
    ("body", "left"),
    [
        ("s = legacy() if flag else make()\n    s.scalar(1)", ["s.scalar(1)"]),
        ("(legacy() if flag else make()).flush()", ["(legacy() if flag else make()).flush()"]),
        ("s = legacy()\n    if flag:\n        s = make()\n    s.flush()\n    s.flush()", ["s.flush()"] * 2),
        ("s: Session = legacy() if flag else make()\n    s.scalar(1)", ["s.scalar(1)"]),
        ("s = legacy() if flag else session\n    s.scalar(1)", ["s.scalar(1)"]),
        ("with (legacy() if flag else make()) as s:\n        s.info", ["legacy() if flag else make()"]),
        ("with (legacy() if flag else make()).begin():\n        pass", ["(legacy() if flag else make()).begin()"]),
        ("read(legacy() if flag else make())", ["legacy() if flag else make()"]),
        ("s = legacy() if flag else make()\n    crud_users.get(entity_id=1, context=s)", ["s"]),
        (
            "s = legacy() if flag else make()\n    crud_users.get(entity_id=1, context=Context(session=s))",
            ["Context(session=s)"],
        ),
        ("s = legacy() if flag else make()\n    s.add(1)", []),
        ("s = legacy() if flag else make()\n    note(s)", []),
        ("s = legacy() if flag else made()\n    s.scalar(1)", []),
        ("s = legacy()\n    s.scalar(1)", []),
    ],
)
def test_an_object_that_is_sync_or_async(tmp_path: Path, body: str, left: list[str]) -> None:
    """When one of its sources is certainly sync and another becomes async, no ``await`` is right for both."""
    source = (
        f"{MIXED}{READ}def note(s): ...\n@router.get('/')\ndef route(session: Session, flag):\n"
        "    make().flush()\n    read(session)\n"
    )
    a = source_analysis(tmp_path, f"{source}    {body}\n")
    assert "route" in names(a)
    assert blocked(a) == [
        (text.removeprefix("(") if "with" in body and "begin" not in body else text, "CV022") for text in left
    ]
    assert codes(a) == ["CV022"] * bool(left)
    assert not left or "`app.m.route`" in a.entries[0].message


def test_an_object_that_may_be_sync_when_no_factory_is_rewritten(tmp_path: Path) -> None:
    """Both sources stay sync, then."""
    a = source_analysis(
        tmp_path, f"{MIXED}@router.get('/')\ndef route(flag):\n    (legacy() if flag else make()).flush()\n"
    )
    assert (a.to_async, a.blocked) == (frozenset(), ())


def test_a_context_manager_of_the_project_is_one_finding(tmp_path: Path) -> None:
    """Whatever it and its users do with the session has the same cause."""
    source = (
        "engine = create_engine(1)\n@contextmanager\ndef work():\n    with create_session(engine) as s:\n"
        "        yield s\n        s.commit()\n"
        f"{ROUTE}with work() as s:\n        s.flush()\n    create_session(engine).flush()\n"
    )
    a = source_analysis(tmp_path, source)
    [cause] = [item for item in a.blocked if item.cause is None]
    assert (cause.code, cause.target, cause.site.line) == ("CV030", "app.m.work", source_line(a, "def work"))
    assert "asynccontextmanager" in (cause.fix or "")
    assert {item.cause for item in a.blocked} == {None, cause.site}
    assert ("s.flush()", "CV030") in blocked(a)


def source_line(analysis: Analysis, text: str) -> int:
    """Return the line of ``app.m`` that has some text."""
    lines = analysis.facts.symbols.index.modules["app.m"].wrapper.module.code.splitlines()
    return next(number for number, line in enumerate(lines, 1) if text in line)


# -- what else the rewrite needs -------------------------------------------------------------------------------


def test_the_annotations_that_change(tmp_path: Path) -> None:
    """Each parameter, result and attribute that has an async object, whether or not the function is converted."""
    source = (
        f"{ENGINE}class Repo:\n    session: Session\n    other: int\n"
        "    def __init__(self, session: Session, name: str):\n        self.session = session\n"
        "    def load(self, more: Session | None = None):\n        return self.session.scalar(1)\n"
        "class Archive:\n    session: Session\n    def __init__(self):\n        self.session = Session(eng)\n"
        "def new() -> Session:\n    return Local()\n"
        "def old() -> Session:\n    return Session(eng)\n"
        "def make_repo(session: Session = Depends(new)) -> Repo:\n    return Repo(session, '')\n"
        "def idle(session: Session): ...\n"
        "@router.get('/')\ndef route(repo: Repo = Depends(make_repo)):\n"
        "    Archive()\n    old()\n    return repo.load()\n"
    )
    a = source_analysis(tmp_path, source)
    assert names(a) == {"Repo.load", "route"}
    assert a.retyped_functions == {
        "app.m.Repo.__init__": ("session",),
        "app.m.Repo.load": ("more",),
        "app.m.make_repo": ("session",),
        "app.m.new": ("return",),
    }
    assert a.retyped_attributes == {"app.m.Repo": ("session",)}


def changing(analysis: Analysis) -> list[str]:
    """Return the annotations of variables and the values of aliases that change."""
    return [text_at(analysis, site) for site in analysis.retyped_elsewhere]


def test_an_iterable_that_a_generator_gives(tmp_path: Path) -> None:
    """It says as much of its items as an iterator."""
    source = (
        f"{ENGINE}from collections.abc import Iterable\ndef get_db() -> Iterable[Session]:\n"
        f"    s = Local()\n    yield s\n    s.close()\n{ROUTE}pass\n"
        "@router.get('/x')\ndef other(s: Session = Depends(get_db)):\n    s.flush()\n"
    )
    assert source_analysis(tmp_path, source).retyped_functions["app.m.get_db"] == ("return",)


@pytest.mark.parametrize(
    ("body", "expected"),
    [
        # a variable of a function: a session that the rewrite makes, one of its own, what nothing is known of
        (f"{ROUTE}s: Session = Local()\n    s.flush()\n", ["Session"]),
        (f"{ROUTE}s: Session | None = None\n    s = Local()\n    s.flush()\n", ["Session | None"]),
        (f"{ROUTE}s: Session = Session(eng)\n    s.flush()\n", []),
        (f"{ROUTE}s: Session = made()\n    s.flush()\n", ["Session"]),
        (f"{ROUTE}s: Session\n    s = session\n    s.flush()\n", ["Session"]),
        (f"{ROUTE}s: list[Session] = [session]\n    session.flush()\n", ["list[Session]"]),
        (f"{ROUTE}s: list[Session] = [session, Session(eng)]\n    session.flush()\n", []),
        (f"{ROUTE}s: tuple[Session, Session] = session, Session(eng)\n    session.flush()\n", []),
        (f"{ROUTE}s: tuple[Session, int] = session, 1\n    session.flush()\n", ["tuple[Session, int]"]),
        (f"def new():\n    s: Session = Local()\n    return s\n{ROUTE}new().flush()\n", ["Session"]),
        (f"def f():\n    s: Session = made()\n    s.flush()\n{ROUTE}session.flush()\n", []),
        # one of a module, by what it is given
        (f"new: Session = Local()\n{ROUTE}new.flush()\n", ["Session"]),
        (f"new: 'Session' = Local()\n{ROUTE}new.flush()\n", ["'Session'"]),
        (f"new: Session = made()\n{ROUTE}session.flush()\n", []),
        (f"new: Session = Session(eng)\n{ROUTE}session.flush()\n", []),
        # an attribute that a method sets
        (
            (
                f"class A:\n    def __init__(self, s: Session):\n        self.s: Session = s\n"
                f"{ROUTE}A(session).s.flush()\n"
            ),
            ["Session"],
        ),
        (f"class A:\n    def __init__(self):\n        self.s: Session = Session(eng)\n{ROUTE}A().s.info\n", []),
        # one in the body of a class has a table of its own
        (f"class A:\n    s: Session\n{ROUTE}a = A()\n    a.s.flush()\n", []),
    ],
)
def test_the_annotations_of_variables_that_change(tmp_path: Path, body: str, expected: list[str]) -> None:
    """They follow what the variable holds, as those of parameters do."""
    assert changing(source_analysis(tmp_path, f"{ENGINE}{body}")) == expected


ALIAS = "from typing import Annotated, Optional, TypeAlias, cast\ndef get_db():\n    yield Local()\n"
DEP = "Annotated[Session, Depends(get_db)]"
USE = "@router.get('/')\ndef route(s: Dep):\n    s.flush()\n"


@pytest.mark.parametrize(
    ("body", "expected"),
    [
        (f"Dep = {DEP}\n{USE}", [DEP]),
        (f"type Dep = {DEP}\n{USE}", [DEP]),
        (f"Dep: TypeAlias = {DEP}\n{USE}", [DEP]),
        (f"Dep: TypeAlias = Session\n{USE}", ["Session"]),
        (f"Dep = {DEP}\n{USE.replace('Dep', 'Dep | None')}", [DEP]),
        (f"Dep = {DEP}\n{USE.replace('Dep', '"Dep"')}", [DEP]),
        (f"Dep = {DEP}\n{USE}def new() -> Dep:\n    return Local()\n", [DEP]),
        (f"Dep = {DEP}\n{USE}    x: Dep = Local()\n", [DEP]),
        (f"Dep = {DEP}\nclass A:\n    s: Dep\n{USE}    a = A()\n    a.s.flush()\n", [DEP]),
        (
            (
                f"Dep = {DEP}\nclass A:\n    s: Dep\n    t: Dep\n"
                "    def __init__(self, t: Session):\n        self.s = Session(eng)\n"
                f"        self.t = t\n{USE}    a = A(s)\n    a.t.flush()\n"
            ),
            [],
        ),
        # another alias, which has to change as well
        (f"Dep = {DEP}\nMaybe = Optional[Dep]\n{USE.replace('Dep', 'Maybe')}", [DEP]),
        (f"Dep = {DEP}\nMaybe = Optional[Dep]\n{USE}", []),
        # both kinds, or something that says nothing
        (f"Dep = {DEP}\n{USE}def old(s: Dep): ...\nold(Session(eng))\n", []),
        (f"Dep = {DEP}\n{USE}def idle(s: Dep): ...\n", []),
        (f"Dep = {DEP}\n{USE}    x: Dep = Session(eng)\n", []),
        (f"Dep = {DEP}\n{USE}    cast(Dep, 1)\n", []),
        (f"Dep = {DEP}\n{USE}def f(x: list[Dep]): ...\n", []),
        (f"Dep = {DEP}\n{USE}def f(x: 'list[Dep]'): ...\n", []),
        (f"Dep = {DEP}\n{USE}    x: list[Dep] = [s]\n", [DEP]),
        (f"Dep = {DEP}\n{USE}    x: tuple[Session, Dep] = s, Session(eng)\n", ["tuple[Session, Dep]"]),
        # of a container
        (
            (
                "Many = list[Session]\nclass Args(BaseModel):\n    sessions: Many\n"
                f"def load(args: Args):\n    args.sessions[0].flush()\n{ROUTE}load(Args(sessions=[session]))\n"
            ),
            ["list[Session]"],
        ),
        (
            f"type By = dict[str, Session]\n{ROUTE}x: By = {{'a': session}}\n    x['a'].flush()\n",
            ["dict[str, Session]"],
        ),
        (f"Pair = tuple[Session, int]\n{ROUTE}x: Pair = session, 1\n    x[0].flush()\n", ["tuple[Session, int]"]),
        (f"Many = list[Session]\n{ROUTE}x: Many = [session, Session(eng)]\n    session.flush()\n", []),
        (
            (
                f"Many = list[Session]\n{ROUTE}x: Many = [session]\n    x[0].flush()\n"
                "def old(x: Many): ...\nold([Session(eng)])\n"
            ),
            [],
        ),
        (f"Dep = {DEP}\n", []),
        (f"Dep = {DEP}\nDep = {DEP}\n{USE}", []),
        # of the class itself: it is replaced where it is used
        (f"Dep = Session\n{USE}", []),
    ],
)
def test_the_aliases_that_change(tmp_path: Path, body: str, expected: list[str]) -> None:
    """One does when all that is annotated with it is async."""
    assert changing(source_analysis(tmp_path, f"{ENGINE}{ALIAS}{body}")) == expected


@pytest.mark.parametrize(
    ("other", "expected"),
    [
        ("from app.m import Dep\n@router.get('/')\ndef other(s: Dep):\n    s.flush()\n", [DEP]),
        ("from app.m import Dep as D\ndef other(s: D):\n    print(s)\n", []),
        ("from app import m\ndef other(s: m.Dep):\n    print(s)\n", []),
        ("def other(s):\n    from app.m import Dep\n    return Dep\n", []),
        ("from app.m import Dep\n", [DEP]),
    ],
)
def test_an_alias_that_other_modules_use(tmp_path: Path, other: str, expected: list[str]) -> None:
    """They count, under any name."""
    a = source_analysis(tmp_path, f"{ENGINE}{ALIAS}Dep = {DEP}\n{USE}", other=other)
    assert changing(a) == expected


@pytest.mark.parametrize(
    ("source", "expected"),
    [
        # One function with a session of either kind.
        (
            (
                "def new() -> Iterator[Session]:\n    s = Local()\n    yield s\n    s.close()\n"
                "def old() -> Iterator[Session]:\n    yield Session(eng)\n@router.get('/')\n"
                "def route(a: Annotated[Session, Depends(new)], b: Session = Depends(old)):\n"
                "    a.flush()\n    b.flush()\n"
            ),
            {"new": ("return",), "route": ("a",)},
        ),
        ("async def f(s: Session, maker: sessionmaker):\n    s.flush()\n", {"f": ("maker", "s")}),
        (
            "def new():\n    return engine\n@router.get('/')\ndef route(e: Engine = Depends(new)):\n    e.dispose()\n",
            {"route": ("e",)},
        ),
        ("def get() -> Engine:\n    return engine\ndef old() -> Engine:\n    return eng\n", {"get": ("return",)}),
        # What keeps it as it is is not known, or is reported.
        (
            "def check(e: Engine):\n    with e.connect() as c:\n        c.execute(1)\nROUTE check(engine)\n",
            {"route": ("session",)},
        ),
        (
            "def make(e: Engine):\n    def inner():\n        e.dispose()\n    inner()\nROUTE make(engine)\n",
            {"route": ("session",)},
        ),
        ("def both(s: Session):\n    s.flush()\nROUTE both(session), both(Session(eng))\n", {"route": ("session",)}),
        (
            (
                "class K:\n    s: Session\n    def __init__(self, s: Session):\n        self.s = s\n"
                "ROUTE k = K(session)\n    K(Session(eng))\n"
            ),
            {"route": ("session",)},
        ),
        ("def pick(s: Session) -> Session:\n    return s\n", {}),
        (
            (
                "def make(s: Session):\n    @functools.cache\n    def inner():\n        s.flush()\n    inner()\n"
                "ROUTE make(session)\n"
            ),
            {"make": ("s",), "route": ("session",)},
        ),
        (
            (
                "def new() -> Session:\n    return Local()\ndef old() -> Session:\n    return Session(eng)\n"
                "if made():\n    def f(a: Session = Depends(new), b: Session = Depends(new)): ...\n"
                "else:\n    def f(a: Session = Depends(new), b: Session = Depends(old)): ...\nx = Depends(f)\n"
            ),
            {"new": ("return",), "f": ("a",)},
        ),
        # The coroutine that nothing awaits there was one before.
        (
            "async def done(s: Session): ...\ndef f(s: Session):\n    return (done(s) for _ in '')\nROUTE f(session)\n",
            {"done": ("s",), "route": ("session",)},
        ),
        (
            "async def done(s: Session): ...\ndef f(s: Session):\n    return map(done, [s])\nROUTE f(session)\n",
            {"done": ("s",), "route": ("session",)},
        ),
        ("def up(c: sqlalchemy.Connection, s: Session): ...\nROUTE up(made(), session)\n", {"route": ("session",)}),
    ],
)
def test_the_origin_of_each_parameter_decides(
    tmp_path: Path, source: str, expected: dict[str, tuple[str, ...]]
) -> None:
    """One that is sync for certain, or not proven to be async, keeps its annotation, and so does what is reported."""
    imports = (
        "from collections.abc import Iterator\nfrom typing import Annotated\nfrom sqlalchemy import Engine\n"
        "from sqlalchemy.orm import sessionmaker\n"
    )
    used = f"{ENGINE}async def start():\n    create_session(engine).flush()\n    Local().flush()\n"
    source = source.replace("ROUTE ", f"{ROUTE}session.flush()\n    ")
    a = source_analysis(tmp_path, f"{imports}{used}{source}")
    assert {name.removeprefix("app.m."): found for name, found in a.retyped_functions.items()} == expected
    assert a.retyped_attributes == {}


@pytest.mark.parametrize(
    ("source", "kept"),
    [
        # What a finding asks its author to change keeps its annotations, in this run and in the next one.
        (
            (
                f"LOCK = made()\ndef hold(fn):\n    def w(session: Session, *a):\n        with LOCK:\n"
                f"            return fn(session, *a)\n    return w\n@hold\n{READ}def f(s: Session):\n    read(s)\n"
            ),
            {"hold.<locals>.w"},
        ),
        (f"@made()\n{READ}def f(s: Session):\n    read(s)\n", {"f"}),
        (
            (
                "class P(Protocol):\n    def go(self, s: Session): ...\nclass A(P):\n    def go(self, s: Session):\n"
                "        s.flush()\ndef use(p: P, s: Session):\n    p.go(s)\n"
                "def f(s: Session):\n    A().go(s)\n    use(A(), s)\n"
            ),
            {"use"},
        ),
        (
            f"def make():\n    {READ.replace('    ', '        ')}    return read\ndef f(s: Session):\n    make()(s)\n",
            {"f"},
        ),
        (f"{READ}def f(s: Session):\n    p = partial(read)\n    p(s)\n", {"f"}),
        # What only names or defines a function, whose own code awaits, does not.
        (
            (
                "def make(session: Session):\n    def check():\n        return session.scalar(1)\n    return check\n"
                "def f(s: Session):\n    make(s)()\n"
            ),
            {"f"},
        ),
        (
            (
                "def make(session: Session):\n    @functools.cache\n    def check():\n        session.flush()\n"
                "    check()\ndef f(s: Session):\n    make(s)\n"
            ),
            set(),
        ),
    ],
)
def test_what_is_reported_keeps_its_annotations(tmp_path: Path, source: str, kept: set[str]) -> None:
    """A second run that found it no longer reported would change them."""
    a = source_analysis(
        tmp_path,
        f"from typing import Protocol\n{source}@router.get('/')\ndef route(session: Session):\n    f(session)\n",
    )
    annotated = {
        name.removeprefix("app.m.")
        for name, info in a.facts.symbols.functions.items()
        if any(parameter.annotation == SESSION for parameter in info.parameters)
    }
    assert annotated - {name.removeprefix("app.m.") for name in a.retyped_functions} == kept


def test_the_annotations_of_a_function_whose_session_stays_sync(tmp_path: Path) -> None:
    """The finding is at the factory of that session, and is not one of the function that uses it."""
    source = f"def new() -> Session:\n    return create_session(1)\n{ROUTE}return new().scalar(1)\n"
    source += "@router.get('/x')\ndef other(db: Session = Depends(new)):\n    db.flush()\n"
    a = source_analysis(tmp_path, source, kept="from app.m import new\ndef report():\n    new().flush()\n")
    assert codes(a) == ["CV020"]
    assert a.retyped_functions == {"app.m.route": ("session",)}


# -- conditions that only some tests would notice ----------------------------------------------------------------


def test_a_generator_read_in_code_that_awaits(tmp_path: Path) -> None:
    """A call of an async generator is not awaited, also where an ``await`` could stand."""
    a = source_analysis(tmp_path, f"def dep():\n    yield {KWIK}\nx = Depends(dep)\nasync def f():\n    next(dep())\n")
    assert (awaited(a), blocked(a)) == ([KWIK], [("dep()", "CV022")])


def test_the_event_loop_has_no_pinned_function(tmp_path: Path) -> None:
    """What both sides reach is pinned, and has no async session."""
    a = source_analysis(tmp_path, f"{READ}{ROUTE}return read(session)\n", kept=KEPT_READ)
    assert "app.m.read" in a.pinned
    assert a.in_event_loop == {"app.m.route"}
    # It still runs in the thread of async code that calls it.
    a = source_analysis(tmp_path, f"{READ}async def f(session: Session):\n    read(session)\n", kept=KEPT_READ)
    assert (a.in_event_loop, a.in_async_code) == ({"app.m.f"}, {"app.m.f", "app.m.read"})


def test_code_in_a_module_that_stays_sync_is_never_edited(tmp_path: Path) -> None:
    """Not even in its coroutines, and not where it runs a forced method in a thread."""
    kept = (
        "from kwik.crud import AutoCRUD\nclass Books(AutoCRUD):\n    def get(self, **_): ...\nbooks = Books()\n"
        f"async def f():\n    {KWIK}\n    await asyncio.to_thread(books.get)\n"
    )
    a = source_analysis(tmp_path, "", kept=kept)
    assert (a.await_sites, a.offload_sites) == ({}, {})
    assert blocked(a) == [(KWIK, "CV022"), ("asyncio.to_thread(books.get)", "CV022")]


def test_asyncio_run_in_a_thread(tmp_path: Path) -> None:
    """A thread has no event loop, so what runs in it may start one."""
    fetch = "async def fetch(): ...\ndef get():\n    return asyncio.run(fetch())\n"
    a = source_analysis(tmp_path, f"{fetch}async def f():\n    await asyncio.to_thread(get)\n")
    assert (a.to_async, a.loop_sites, a.blocked) == (frozenset(), {}, ())
    assert "app.m.get" not in a.in_async_code


def test_a_name_with_a_sync_and_an_async_definition(tmp_path: Path) -> None:
    """Which of them a call runs is not known, so neither changes."""
    source = f"if made():\n    async def f(): ...\nelse:\n    def f():\n        {KWIK}\n"
    for text in (source, f"if made():\n    def f():\n        {KWIK}\nelse:\n    async def f(): ...\n"):
        a = source_analysis(tmp_path, text)
        assert (a.to_async, blocked(a)) == (frozenset(), [(KWIK, "CV030")])
    # The sync one is on the side of the code that stays sync and calls it, and so is what it calls.
    source = f"{READ}if made():\n    async def f(s): ...\nelse:\n    def f(s):\n        read(s)\n"
    a = source_analysis(tmp_path, source, kept="from app.m import f\ndef report():\n    f(made())\n")
    assert a.pinned["app.m.read"] == "app.kept.report"
    assert a.split_needed == {"app.m.read": ("app.m.f", "app.kept.report")}


def test_the_first_root_by_name_is_reported(tmp_path: Path) -> None:
    """Of several that are as near, whatever their order in the source."""
    routes = "".join(f"@router.get('/{n}')\ndef {n}(session: Session):\n    read(session)\n" for n in ("zeta", "alpha"))
    kept = "".join(f"def {n}():\n    read(Session(eng))\n" for n in ("second", "first"))
    a = source_analysis(tmp_path, READ + routes, kept=f"from app.m import read\n{kept}")
    assert a.split_needed == {"app.m.read": ("app.m.alpha", "app.kept.first")}
    source = f"{READ}def b(s):\n    read(s)\ndef c(s):\n    read(s)\n"
    a = source_analysis(
        tmp_path / "other", f"{source}def zeta():\n    b(Session(eng))\ndef alpha():\n    c(Session(eng))\n"
    )
    assert a.pinned == {"app.m.b": "app.m.zeta", "app.m.c": "app.m.alpha", "app.m.read": "app.m.alpha"}


@pytest.mark.parametrize("query", ["event.contains", "event.remove"])
@pytest.mark.parametrize("place", ["{0}\n{1}\n", "{1}\n{0}\n"])
def test_a_handler_that_is_looked_up_as_well(tmp_path: Path, query: str, place: str) -> None:
    """SQLAlchemy calls it with the sync session all the same."""
    uses = place.format(f"{query}(Session, 'x', on)", "event.listen(Session, 'x', on)")
    a = source_analysis(tmp_path, f"{READ}def on(session: Session):\n    session.execute(1)\n    read(session)\n{uses}")
    assert a.sync_only == {"app.m.on": EVENT_HANDLER}
    assert set(a.pinned) == {"app.m.on", "app.m.read"}
    assert (a.retyped_functions, a.blocked) == ({}, ())
    # So it does when something else calls it too.
    uses = place.format("list(map(on, 'ab'))", "event.listen(Session, 'x', on)")
    a = source_analysis(tmp_path, f"def on(session: Session):\n    session.execute(1)\n{uses}")
    assert (a.sync_only, set(a.pinned), a.blocked) == ({"app.m.on": EVENT_HANDLER}, {"app.m.on"}, ())
    # One that is only looked up is a function as any other.
    a = source_analysis(tmp_path, f"{LOAD}{query}(Session, 'x', load)\n")
    assert (names(a), a.sync_only) == ({"load"}, {})


def test_a_forced_method_given_as_a_callback(tmp_path: Path) -> None:
    """Kwik awaits it, so it is converted, and the place that calls it without awaiting is reported."""
    source = "from kwik.crud import AutoCRUD\nclass Books(AutoCRUD):\n    def get(self, **_): ...\n"
    a = source_analysis(tmp_path, f"{source}x = map(Books().get, 'ab')\n")
    assert (names(a), a.sync_only) == ({"Books.get"}, {})
    assert blocked(a) == [("Books().get", "CV030")]


# -- an object that may be of several classes ------------------------------------------------------------------


STORES = f"class Memory:\n    def get(self, x): return x\nclass Repo:\n    def get(self, x): return {KWIK}\n"
IN_CLASS = "class A:\n    {}\n    def go(self): return self.{}.get(1)\nclass B(A):\n    {}\n"


@pytest.mark.parametrize(
    "source",
    [
        IN_CLASS.format("kind = Memory", "kind()", "kind = Repo"),
        IN_CLASS.format("kind = Repo", "kind()", "kind = Memory"),
        IN_CLASS.format("repo = Memory()", "repo", "repo = Repo()"),
        IN_CLASS.format("repo: Memory = Memory()", "repo", "repo: Repo = Repo()"),
        IN_CLASS.format("def __init__(self): self.repo = Memory()", "repo", "def __init__(self): self.repo = Repo()"),
        IN_CLASS.format("def __init__(self): self.repo = Repo()", "repo", "def __init__(self): self.repo = Memory()"),
        f"{IN_CLASS.format('def __init__(self): self.repo = Memory()', 'repo', 'pass')}a = A()\na.repo = Repo()\n",
        "def go(x):\n    r = Memory()\n    if x:\n        r = Repo()\n    return r.get(1)\n",
    ],
)
def test_an_object_that_may_be_of_two_classes(tmp_path: Path, source: str) -> None:
    """A call of a method that is a coroutine in one of them only cannot be awaited: it is reported once."""
    a = source_analysis(tmp_path, STORES + source)
    assert "Repo.get" in names(a)
    assert [(target, code) for target, code in blocked(a) if ".get(1)" in target] == blocked(a)
    [entry] = a.entries
    assert (entry.code, "`app.m.Repo.get` without awaiting" in entry.message) == ("CV022", True)
    assert "the object may be of another class as well, with `app.m.Memory.get`" in entry.message
    assert "make the method a coroutine in every class that may be there" in (entry.fix or "")


@pytest.mark.parametrize(
    "source",
    [
        # A class that derives from the other one has a method of the same family.
        "class Own(Repo):\n    def get(self, x): return 2\n" + IN_CLASS.format("kind = Repo", "kind()", "kind = Own"),
        IN_CLASS.format("repo = Repo()", "repo", "other = Memory()"),
        "def go(r: Repo | None): return r.get(1)\n",
    ],
)
def test_an_object_whose_method_is_certain(tmp_path: Path, source: str) -> None:
    """The other class does not have the method, or has one that is converted with it."""
    a = source_analysis(tmp_path, STORES + source)
    assert (codes(a), len(awaited(a))) == ([], 1 + (".get(1)" in source))


OWN_GO = IN_CLASS.format("repo = Memory()", "repo", "repo = Repo()\n    def go(self): return {}")


def test_a_method_that_no_object_of_the_other_class_runs(tmp_path: Path) -> None:
    """A class with a method of its own in the place of the one that is read says nothing of its attributes."""
    a = source_analysis(tmp_path, STORES + OWN_GO.format("self.repo.get(1)"))
    assert (names(a), codes(a)) == ({"Repo.get", "A.go", "B.go"}, [])
    assert awaited(a) == [KWIK, "self.repo.get(1)"]


@pytest.mark.parametrize("call", ["super().go()", "A.go(self)", "super(B, self).go()"])
def test_a_method_that_the_one_in_its_place_calls(tmp_path: Path, call: str) -> None:
    """Then it runs for the objects of the other class as well."""
    a = source_analysis(tmp_path, STORES + OWN_GO.format(call))
    [entry] = a.entries
    assert (entry.code, "`app.m.A.go` uses `app.m.Repo.get` without" in entry.message) == ("CV022", True)


def test_two_classes_whose_methods_both_become_coroutines(tmp_path: Path) -> None:
    """Then the call of the known one is awaited, whatever the object is."""
    both = STORES.replace("return x\n", f"return {KWIK}\n")
    a = source_analysis(tmp_path, both + IN_CLASS.format("kind = Memory", "kind()", "kind = Repo"))
    assert ("self.kind().get(1)" in awaited(a), codes(a)) == (True, [])


def test_a_fake_that_a_test_puts_in_an_object(tmp_path: Path) -> None:
    """It says nothing of the application."""
    service = "class A:\n    def __init__(self): self.repo = Repo()\n    def go(self): return self.repo.get(1)\n"
    test = "from app.m import A\nclass Fake:\n    def get(self, x): return 1\n"
    test += "def test_go():\n    a = A()\n    a.repo = Fake()\n    a.go()\n"
    source = f"{HEADER}{STORES}{service}"
    a = analyse_(tmp_path, project(tmp_path, {"src/app/m.py": source, "tests/test_m.py": test}))
    assert "app.m.A.go" in a.to_async
    assert "self.repo.get(1)" in awaited(a)


# -- a method under another name -------------------------------------------------------------------------------


OWNER = "class Store:\n    def drop(self, session: Session, x):\n        session.scalar(x)\n"


@pytest.mark.parametrize(
    ("body", "call"),
    [
        ("commit = session.commit\n    commit()", "commit()"),
        ("commit = getattr(session, 'commit')\n    commit()", "commit()"),
        ("getattr(session, 'commit')()", "getattr(session, 'commit')()"),
        ("scalar = session.scalar\n    return scalar(1) + 1", "scalar(1)"),
        ("get = getattr(ctx.session, 'get', None)\n    if get: get(1, 2)", "get(1, 2)"),
        ("def later():\n        return 1\n    commit = session.commit\n    commit(), later()", "commit()"),
        ("get = crud_users.get\n    get(entity_id=1, context=ctx)", "get(entity_id=1, context=ctx)"),
        (
            "getattr(crud_users, 'get')(entity_id=1, context=ctx)",
            "getattr(crud_users, 'get')(entity_id=1, context=ctx)",
        ),
    ],
)
def test_a_method_of_a_session_or_of_kwik_under_another_name(tmp_path: Path, body: str, call: str) -> None:
    """It gives the same coroutine: the call is awaited."""
    a = source_analysis(tmp_path, f"{ROUTE}{body}\n")
    assert (names(a), awaited(a), codes(a)) == ({"route"}, [call], [])
    # A sync session stays as it is, and so does an object that is none.
    if "crud_users" not in body:
        sync = body.replace("ctx.session", "session")
        for made in ("Session(eng)", "made()"):
            a = source_analysis(tmp_path, f"def script():\n    session = {made}\n    {sync}\n")
            assert (names(a), a.blocked) == (set(), ())


@pytest.mark.parametrize(
    ("body", "calls"),
    [
        ("connection = session.connection\n    c = connection()\n    c.execute(1)", ["connection()", "c.execute(1)"]),
        (
            "c = getattr(session, 'connection')()\n    c.execute(1)",
            ["getattr(session, 'connection')()", "c.execute(1)"],
        ),
        ("begin = session.begin\n    with begin() as tx: tx.commit()", ["tx.commit()"]),
        ("begin = session.begin_nested\n    tx = begin()\n    tx.rollback()", ["begin()", "tx.rollback()"]),
        ("connect = create_engine(1).connect\n    with connect() as c: c.execute(1)", ["c.execute(1)"]),
        ("begin = create_engine(1).begin\n    with begin() as c: c.execute(1)", ["c.execute(1)"]),
    ],
)
def test_what_a_method_under_another_name_gives(tmp_path: Path, body: str, calls: list[str]) -> None:
    """A connection or transaction is an async one there too: each call on it is awaited, or has an entry."""
    a = source_analysis(tmp_path, f"{ROUTE}{body}\n")
    assert names(a) == {"route"}
    assert sorted([*awaited(a), *(call for call, _ in blocked(a))]) == sorted(calls)
    sync = body.replace("create_engine", "sqlalchemy.create_engine")
    a = source_analysis(tmp_path, f"def script():\n    session = Session(eng)\n    {sync}\n")
    assert (names(a), a.blocked) == (set(), ())


@pytest.mark.parametrize(
    "body",
    [
        "drop = getattr(store, 'drop', None)\n    if drop is not None:\n        drop(session, 1)",
        "drop = store.drop\n    drop(session, 1)",
        "getattr(store, 'drop')(session, 1)",
        "getattr(store, 'drop')(x=1, session=session)",
    ],
)
def test_a_method_of_the_project_under_another_name(tmp_path: Path, body: str) -> None:
    """The function is followed, with what it is given."""
    a = source_analysis(tmp_path, f"{OWNER}{ROUTE}store = Store()\n    {body}\n")
    assert (names(a), codes(a)) == ({"Store.drop", "route"}, [])
    assert any("drop" in call for call in awaited(a))
    sync = f"{OWNER}def script():\n    session, store = Session(eng), Store()\n    {body}\n"
    assert names(source_analysis(tmp_path, sync)) == set()


@pytest.mark.parametrize(
    "body",
    [
        "commit = session.commit\n    commit = made()\n    commit()",
        "getattr(session, made())()",
        "[commit() for commit in made()], session.info",
        "commit = session.commit if made() else made\n    commit()",
    ],
)
def test_a_name_that_is_not_certainly_a_method(tmp_path: Path, body: str) -> None:
    """It has several values, or one that is not written out."""
    a = source_analysis(tmp_path, f"{ROUTE}{body}\n")
    assert (names(a), awaited(a)) == (set(), [])
