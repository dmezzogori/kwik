"""Tests for sessions of both kinds, in containers, closures and transactions, and for connections and engines."""

import re
from pathlib import Path

import pytest
from kwik_migrate.convert.analysis import Analysis
from kwik_migrate.convert.resolve import Resolved

from tests.conftest import write

from .conftest import analyse_, resolve_in
from .snippets import (
    KWIK,
    READ,
    ROUTE,
    awaited,
    blocked,
    codes,
    convert_analysed,
    copy_converted,
    names,
    source_analysis,
    text_at,
)

ENGINES = (
    "from sqlalchemy import Engine\nfrom sqlalchemy.ext.asyncio import AsyncEngine, create_async_engine\n"
    "from sqlalchemy.orm import sessionmaker\nengine = create_engine(1)\n"
)
USED = f"{ROUTE}create_session(engine).flush()\n"
COPY = "def copy(src: Session, dst: Session):\n    dst.add(src.scalar(1))\n    dst.commit()\n"
REPO = (
    "class Repo:\n    def __init__(self, session: Session):\n        self.session = session\n"
    "        self.old = Session(eng)\n    def go(self):\n        self.session.add(self.old.scalar(1))\n"
    "        self.session.commit()\n"
)


def retyped(analysis: Analysis) -> dict[str, tuple[str, ...]]:
    """Return the table of the annotations of functions, without the module they are in."""
    return {name.removeprefix("app.m."): found for name, found in analysis.retyped_functions.items()}


# -- a sync session and an async one ---------------------------------------------------------------------------


@pytest.mark.parametrize(
    ("source", "name", "given"),
    [
        (
            f"{COPY}{ROUTE}old = Session(eng)\n    copy(old, session)\n",
            "copy",
            ["`old` (`Session(eng)` in `app.m.route`) is sync", "`session` is async"],
        ),
        (
            f"{REPO}{ROUTE}Repo(session).go()\n",
            "Repo.go",
            [
                "`Repo(session).old` (`Session(eng)` in `app.m.Repo.__init__`) is sync",
                "`Repo(session).session` is async",
            ],
        ),
        (
            f"{COPY.replace('def ', 'async def ')}{ROUTE}copy(Session(eng), session)\n",
            "copy",
            ["`Session(eng)` is sync", "`session` is async"],
        ),
        (
            f"def many(*all: Session):\n    for s in all:\n        s.flush()\n{ROUTE}many(session, Session(eng))\n",
            "many",
            ["`Session(eng)` is sync", "`session` is async"],
        ),
        (
            (
                "def many(all: list[Session]):\n    for s in all:\n        s.flush()\n"
                f"{ROUTE}many([session, Session(eng)])\n    many([Session(eng)])\n"
            ),
            "many",
            ["`[session, Session(eng)][...]` is one or the other"],
        ),
    ],
)
def test_a_call_with_a_session_of_either_kind(tmp_path: Path, source: str, name: str, given: list[str]) -> None:
    """The function is on both sides because of one call, and its one finding names the two sessions."""
    a = source_analysis(tmp_path, source)
    assert f"app.m.{name}" in a.split_needed
    assert name not in names(a)
    [entry] = [entry for entry in a.entries if entry.code == "CV020"]
    assert f"`app.m.{name}` gets a sync session and an async one from one call in `app.m.route`" in entry.message
    assert all(text in entry.message for text in given)
    assert {code for _, code in blocked(a)} == {"CV020"}


def test_a_call_with_sessions_that_both_stay_sync(tmp_path: Path) -> None:
    """The factory of the second one is not rewritten, since nothing async needs it."""
    a = source_analysis(tmp_path, f"{COPY}{ROUTE}copy(Session(eng), create_session(create_engine(1)))\n")
    assert (a.to_async, a.split_needed, a.blocked, a.entries) == (frozenset(), {}, (), ())


SIZE = "def count(s: Session):\n    return s.scalar(1)\n"
NIGHTLY = "async def nightly(s: Session):\n    return await s.run_sync(count)\n"
RUN_BY_RUN_SYNC = "gets a sync session as a function run by `run_sync`"


@pytest.mark.parametrize(
    ("source", "body", "way"),
    [
        (f"{SIZE}{NIGHTLY}", "return count(session)\n", RUN_BY_RUN_SYNC),
        (f"{SIZE}{NIGHTLY}", "return asyncio.to_thread(count, session)\n", RUN_BY_RUN_SYNC),
        (f"{READ}{SIZE.replace('s.scalar(1)', 'read(s)')}{NIGHTLY}", "return count(session)\n", RUN_BY_RUN_SYNC),
        (f"{SIZE}{NIGHTLY}def total(s: Session):\n    return count(s)\n", "return total(session)\n", RUN_BY_RUN_SYNC),
        (
            f"{SIZE}event.listen(Session, 'before_flush', count)\n",
            "count(session)\n",
            "gets a sync session as an event handler of SQLAlchemy",
        ),
    ],
)
def test_a_function_that_sqlalchemy_calls_too(tmp_path: Path, source: str, body: str, way: str) -> None:
    """What calls it with the sync session inside an async one keeps it sync, and async code has only the async one."""
    a = source_analysis(tmp_path, f"{source}{ROUTE}{body}")
    assert names(a) == set()
    assert codes(a) == ["CV020"] * len(a.split_needed)
    assert f"`app.m.count` is reached from `app.m.route`, which is async, and {way}" in [e.message for e in a.entries]
    assert {code for _, code in blocked(a)} == {"CV020"}


def test_a_background_task_that_run_sync_runs_too(tmp_path: Path) -> None:
    """The event loop runs it with the session that it is added with."""
    route = (
        "@router.get('/')\ndef route(tasks: BackgroundTasks, session: Session):\n    tasks.add_task(count, session)\n"
    )
    a = source_analysis(tmp_path, f"from fastapi import BackgroundTasks\n{SIZE}{NIGHTLY}{route}")
    assert (codes(a), names(a), a.split_needed) == (["CV020"], set(), {"app.m.count": ("app.m.count", "app.m.count")})


@pytest.mark.parametrize(
    ("source", "body"),
    [
        (f"{SIZE}{NIGHTLY}", "count(session.sync_session)\n"),
        (f"{SIZE}{NIGHTLY}", "count(Session(eng))\n"),
        (f"{SIZE.replace('.scalar(1)', '.info')}{NIGHTLY}", "count(session)\n"),
        (f"{SIZE}async def daily(s: Session):\n    await s.run_sync(lambda x: count(x))\n{NIGHTLY}", "return 1\n"),
    ],
)
def test_a_function_that_only_gets_sync_sessions(tmp_path: Path, source: str, body: str) -> None:
    """It is right as it is, and so is one that awaits nothing on what it gets."""
    a = source_analysis(tmp_path, f"{source}{ROUTE}{body}")
    assert (names(a), a.split_needed, a.blocked, a.entries) == (set(), {}, (), ())


def test_a_test_of_a_function_that_run_sync_runs(tmp_path: Path) -> None:
    """The session of the test becomes async, and the function keeps needing a sync one."""
    write(tmp_path / "tests/test_m.py", "from app.m import count\n\n\ndef test_count(session):\n    count(session)\n")
    a = source_analysis(tmp_path, f"{SIZE}{NIGHTLY}")
    [entry] = a.entries
    assert (entry.code, a.split_needed) == ("CV054", {})
    assert "stays sync for `app.m.count`" in entry.message


SYNC = "async def sync(s: Session):\n    s.add(1)\n    s.commit()\n"
OF_CONTEXT = "async def sync(ctx: Context):\n    crud_users.get(entity_id=1, context=ctx)\n    ctx.session.flush()\n"
OF_ENGINE = "async def sync(e: sqlalchemy.Engine):\n    create_session(e).flush()\n"
OF_REPO = (
    "class Repo:\n    def __init__(self, s: Session):\n        self.s = s\n"
    "    async def sync(self):\n        self.s.flush()\n"
)
SCRIPT = f"{SYNC}def script():\n    with session_scope(engine=create_engine(1)) as s:\n        {{}}\n"
MADE = "def script():\n    s = create_session(create_engine(1))\n    asyncio.run(sync({}))\n"
HANDS_ON = f"{SYNC}def run(s: Session):\n    asyncio.run(sync(s))\n"


@pytest.mark.parametrize(
    ("source", "place"),
    [
        (SCRIPT.format("asyncio.run(sync(s))"), "sync(s)"),
        (SCRIPT.format("asyncio.new_event_loop().run_until_complete(sync(s=s))"), "sync(s=s)"),
        (SCRIPT.format("job = sync(s)\n        asyncio.run(job)"), "sync(s)"),
        (SCRIPT.format("anyio.run(sync, s, backend='asyncio')"), "sync"),
        (SCRIPT.format("anyio.run(partial(sync, s))"), "sync"),
        (f"{SYNC}{MADE.format('s')}", "sync(s)"),
        (f"{SYNC}{MADE.replace('create_session(', 'create_session_factory(').format('s()')}", "sync(s())"),
        (f"{OF_CONTEXT}{MADE.format('Context(s, None)')}", "sync(Context(s, None))"),
        (f"{OF_ENGINE}{MADE.format('create_engine(1)')}", "sync(create_engine(1))"),
        (f"{OF_REPO}{MADE.replace('sync', 'Repo(s).sync').format('')}", "Repo(s).sync()"),
        # Nothing async leads to what gets the session here, so it is a sync one.
        (f"{HANDS_ON}def script():\n    run(create_session(create_engine(1)))\n", "sync(s)"),
        (HANDS_ON, "sync(s)"),
    ],
)
def test_sync_code_that_gives_its_session_to_a_coroutine(tmp_path: Path, source: str, place: str) -> None:
    """The function awaits what it does with the session from now on, and the code that starts it stays sync."""
    a = source_analysis(tmp_path, source)
    assert (names(a), blocked(a), codes(a)) == (set(), [(place, "CV022")], ["CV022"])
    assert awaited(a)
    [entry] = a.entries
    assert "sync` a sync engine or session, where an async one is needed" in entry.message
    assert "async def" in (entry.fix or "")


IN_SCRIPT = "def script():\n    with session_scope(engine=create_engine(1)) as s:\n        {}"
MAIN_OF = "async def main():\n            {}\n        asyncio.run(main())\n"
MAIN_IN = f"{SYNC}{IN_SCRIPT.format(MAIN_OF)}"
MAKE = "def make():\n    s = create_session(create_engine(1))\n    return s\n"


@pytest.mark.parametrize(
    ("source", "places", "giver"),
    [
        (MAIN_IN.format("await sync(s)"), ["sync(s)"], "script"),
        (MAIN_IN.format("await asyncio.gather(sync(s), sync(s=s))"), ["sync(s)", "sync(s=s)"], "script"),
        (
            MAIN_IN.format("async def go():\n                await sync(s)\n            await go()"),
            ["sync(s)"],
            "script",
        ),
        # What the callers of the code around it give is a sync one as well.
        *(
            (
                f"{SYNC}def run({s}):\n    async def main():\n        await sync(s)\n    asyncio.run(main())\n",
                ["sync(s)"],
                "run",
            )
            for s in ("s: Session", "s")
        ),
        # The function that awaits may have made it, or called what does.
        (f"{SYNC}{MAKE}async def main():\n    await sync(make())\n", ["sync(make())"], "make"),
        (
            f"{SYNC}{MAKE.replace('def make', 'async def main').replace('return s', 'await sync(s)')}",
            ["sync(s)"],
            "main",
        ),
        (
            f"{SYNC}s = create_session(create_engine(1))\nasync def main():\n    await sync(s)\nasyncio.run(main())\n",
            ["sync(s)"],
            "",
        ),
    ],
)
def test_a_main_function_that_gets_the_session_around_it(
    tmp_path: Path, source: str, places: list[str], giver: str
) -> None:
    """The function in the script awaits, and what makes the session stays sync: the script has the one entry."""
    a = source_analysis(tmp_path, source)
    assert (names(a), blocked(a), codes(a)) == (set(), [(place, "CV022") for place in places], ["CV022"])
    name = f"app.m.{giver}".removesuffix(".")
    assert f"`{name}` gives `app.m.sync` a sync engine or session" in a.entries[0].message


@pytest.mark.parametrize(
    ("start", "count"),
    [("anyio.run(main)", 1), ("job = main()\n    asyncio.run(job)", 1), ("asyncio.run(sleep())\n    main()", 0)],
)
def test_what_runs_the_function_that_gets_the_session_around_it(tmp_path: Path, start: str, count: int) -> None:
    """Nothing tells which session the callers give, unless the code starts an event loop for this very function."""
    source = f"{SYNC}async def sleep(): ...\ndef run(s: Session):\n    async def main():\n        await sync(s)\n"
    assert codes(source_analysis(tmp_path, f"{source}    {start}\n")) == ["CV022"] * count


GET_DB = "from typing import Annotated\ndef get_db():\n    s = create_session(create_engine(1))\n    yield s\n"
GET_DB += "    s.close()\n"


@pytest.mark.parametrize(
    ("parameters", "later"),
    [
        ("s: Annotated[Session, Depends(get_db)]", []),
        ("s: Session = Depends(get_db)", []),
        ("s: Session", ["CV022"]),
        ("other: Annotated[Session, Depends(get_db)], s: Session", ["CV022"]),
    ],
)
def test_a_session_that_a_dependency_gives_to_a_coroutine(tmp_path: Path, parameters: str, later: list[str]) -> None:
    """The dependency gives an async one once it is converted, and then nothing is left to say of the function."""
    a = source_analysis(tmp_path / "first", f"{SYNC}{GET_DB}def run({parameters}):\n    asyncio.run(sync(s))\n")
    assert codes(a) == ["CV022"]
    assert codes(analyse_(copy_converted(a, tmp_path / "second"))) == later


def test_a_main_function_that_gets_what_a_session_factory_out_of_sight_gives(tmp_path: Path) -> None:
    """Only what makes the factory tells whether its sessions are sync ones."""
    main = "async def main(app):\n    await sync(app.state.SessionLocal())\n"
    assert source_analysis(tmp_path / "unknown", f"{SYNC}{main}").entries == ()
    made = "def script():\n    make = create_session_factory(create_engine(1))\n    async def main():\n"
    a = source_analysis(tmp_path / "known", f"{SYNC}{made}        await sync(make())\n    asyncio.run(main())\n")
    assert "`app.m.script` gives `app.m.sync` a sync engine or session" in a.entries[0].message


def test_a_main_function_that_gets_an_object_with_the_session(tmp_path: Path) -> None:
    """What calls the function has the entry, and what the function gives on has no second one."""
    job = "class Job:\n    def __init__(self):\n        self.s = create_session(create_engine(1))\n"
    job += (
        "    async def main(self):\n        await sync(self.s)\n    def run(self):\n        asyncio.run(self.main())\n"
    )
    [entry] = source_analysis(tmp_path, f"{SYNC}{job}").entries
    assert "`app.m.Job.run` gives `app.m.Job.main` a sync engine or session" in entry.message


DB = (
    "class Db:\n    def __init__(self):\n        self.engine = create_engine(1)\n"
    "        self.session = create_session(self.engine)\n    def reset(self):\n"
)


@pytest.mark.parametrize(
    "again",
    [
        "        self.engine = self.session.get_bind()\n        self.session = create_session(self.engine)\n",
        (
            "        self.session = create_session(self.session.bind)\n"
            "    def more(self):\n        self.session = create_session(self.session.bind)\n"
        ),
    ],
)
def test_a_main_function_that_gets_a_session_made_of_the_one_before(tmp_path: Path, again: str) -> None:
    """Each factory needs the other one then, so none of them is the last."""
    a = source_analysis(tmp_path, f"{SYNC}{DB}{again}db = Db()\nasync def main():\n    await sync(db.session)\n")
    assert blocked(a) == [("sync(db.session)", "CV022")]
    [entry] = a.entries
    assert "`app.m.Db.__init__` gives `app.m.sync` a sync engine or session" in entry.message


def test_a_main_function_that_uses_the_session_around_it_too(tmp_path: Path) -> None:
    """What makes the session has an entry for that already, which covers the function that gets it."""
    a = source_analysis(tmp_path, MAIN_IN.format("s.flush()\n            await sync(s)"))
    assert codes(a) == ["CV022"]
    assert ("sync(s)", "CV022") in blocked(a)
    assert "a session that `app.m.script.<locals>.main` uses" in a.entries[0].message


GO = "async def go(s):\n    await sync(s)\n"
JOB_OF = "class Job:\n    def __init__(self, session):\n        self.s = session\n"
JOB_OF += "    async def run(self):\n        await sync(self.s)\n"
SHOW = "async def show(s: Session):\n    print(s.info)\n"
BY_KIND = (
    "import inspect\nfrom sqlalchemy.ext.asyncio import AsyncSession\ndef by_kind(fn):\n"
    "    async def later(s: AsyncSession):\n        await s.flush()\n        return await fn(s)\n"
    "    def now(s: Session):\n        return fn(s)\n    return later if inspect.iscoroutinefunction(fn) else now\n"
    "@by_kind\ndef load(s: Session):\n    return s.scalar(1)\n@by_kind\nasync def more(s: AsyncSession):\n"
    "    return await s.scalar(1)\n@router.get('/')\nasync def route(session: AsyncSession):\n    await more(session)\n"
)
FLUSH = "def flush(s: Session):\n    s.flush()\n"
IN_MAIN = IN_SCRIPT.replace("def script()", "if __name__ == '__main__'")
JOBS_OF = (
    "class Job:\n    async def run(self, s: Session):\n        s.scalar(1)\n"
    "class Other:\n    async def run(self, s): ...\n"
)
CALLS = "def go(step, *args, **kw):\n    return asyncio.run(step(*args, **kw))\n"
KEEPS = "JOBS = {}\ndef keep(fn, name='a'):\n    JOBS[name] = fn\n    return fn\n"
UNTYPED = [
    (GO, "asyncio.run(go(s))", "go(s)", "sync"),
    (GO, "anyio.run(go, s)", "go", "sync"),
    (GO.replace("await sync", "print(1)\n    await sync"), "job = go(s)\n        asyncio.run(job)", "go(s)", "sync"),
    (GO.replace("sync(s)", "asyncio.gather(sync(s))"), "asyncio.run(go(s))", "go(s)", "sync"),
    (GO.replace("(s):", "(*, s=None):"), "asyncio.run(go(s=s))", "go(s=s)", "sync"),
    (f"{GO}async def main(s):\n    await go(s)\n", "asyncio.run(main(s))", "main(s)", "sync"),
    (JOB_OF, "asyncio.run(Job(s).run())", "Job(s).run()", "sync"),
    # the function is given too, or comes from a table, an object or a decorator that keeps it
    ("async def go(s, step):\n    await step(s)\n", "asyncio.run(go(s, sync))", "go(s, sync)", "sync"),
    ("def go(step, s):\n    asyncio.run(step(s))\n", "go(sync, s)", "go(sync, s)", "sync"),
    (
        "async def go(s, steps):\n    for step in steps:\n        await step(s)\n",
        "asyncio.run(go(s, [sync]))",
        "go(s, [sync])",
        "sync",
    ),
    ("JOBS = {'a': sync}\n", "asyncio.run(JOBS[made](s))", "JOBS[made](s)", "sync"),
    ("JOBS = [sync]\n", "for job in JOBS:\n            asyncio.run(job(s))", "job(s)", "sync"),
    (
        (
            "JOBS = {}\ndef job(fn):\n    JOBS[fn.__name__] = fn\n    return fn\n"
            "@job\nasync def later(s: Session):\n    s.scalar(1)\n"
        ),
        "asyncio.run(JOBS['later'](s))",
        "JOBS['later'](s)",
        "later",
    ),
    (
        (
            "JOBS = {}\ndef job(fn):\n    JOBS[fn.__name__] = fn\n    return fn\n"
            "if made:\n    @job\n    async def later(s: Session):\n        s.scalar(1)\n"
            "else:\n    async def later(s: Session):\n        s.scalar(2)\n"
        ),
        "asyncio.run(JOBS['later'](s))",
        "JOBS['later'](s)",
        "later",
    ),
    (
        (
            "class Job:\n    async def run(self, s: Session):\n        s.scalar(1)\n"
            "JOBS = [Job()]\nasync def go(s):\n    for job in JOBS:\n        await job.run(s)\n"
        ),
        "asyncio.run(go(s))",
        "go(s)",
        "Job.run",
    ),
    *(
        (
            (
                f"{JOBS_OF}async def go(s, jobs):\n    for job in jobs{of}:\n        await job.run(s)\n"
                "async def each(jobs, s):\n    await go(s, jobs=jobs)\n"
            ),
            start.format(call),
            call,
            "Job.run",
        )
        for of, start, call in (
            ("", "asyncio.run({})", "go(s, [Job(), Other()])"),
            ("", "jobs = (Job(),)\n        asyncio.run({})", "each(jobs, s)"),
            (".values()", "asyncio.run({})", "go(s, {'a': Job()})"),
        )
    ),
    (CALLS, "go(sync, s, n='b')", "go(sync, s, n='b')", "sync"),
    (f"{JOBS_OF}{CALLS}", "go(Job().run, s)", "go(Job().run, s)", "Job.run"),
    (f"{KEEPS}keep(sync)\n", "asyncio.run(JOBS['a'](s))", "JOBS['a'](s)", "sync"),
    ("def go(step, s):\n    asyncio.run(step(s))\n", "made.submit(go, sync, s)", "go", "sync"),
    # a plain function becomes a coroutine when an ``async def`` one calls it
    (f"{FLUSH}async def go(s):\n    flush(s)\n", "asyncio.run(go(s))", "go(s)", "flush"),
]


@pytest.mark.parametrize(("script", "giver"), [(IN_SCRIPT, "app.m.script"), (IN_MAIN, "app.m")])
@pytest.mark.parametrize(("functions", "start", "place", "needs"), UNTYPED)
def test_a_sync_session_that_a_coroutine_gives_on(  # noqa: PLR0913, PLR0917
    tmp_path: Path, functions: str, start: str, place: str, needs: str, script: str, giver: str
) -> None:
    """Nothing says what it gets, and it gives it to a function that awaits: the call in the script has the entry."""
    a = source_analysis(tmp_path, f"{SYNC}{functions}{script.format(start)}\n")
    assert (blocked(a), codes(a)) == ([(place, "CV022")], ["CV022"])
    [entry] = a.entries
    assert f"`{giver}` gives `app.m.{needs}` a sync engine or session" in entry.message
    assert "`kwik.database.create_async_session`" in (entry.fix or "")


def test_a_coroutine_of_a_registry_that_a_thread_gets(tmp_path: Path) -> None:
    """A thread runs nothing of it, so the entry is for that, and there is none for the session that it is given."""
    source = "JOBS = {}\ndef job(fn):\n    JOBS[fn.__name__] = fn\n    return fn\n"
    source += "@job\nasync def later(s: Session):\n    await s.scalar(1)\n"
    a = source_analysis(
        tmp_path, f"{source}async def go():\n    await asyncio.to_thread(JOBS['later'], Session(eng))\n"
    )
    [entry] = a.entries
    assert (entry.code, "a decorator keeps it" in entry.message) == ("CV022", True)


def test_a_method_of_a_session_that_is_named_where_only_a_name_leads(tmp_path: Path) -> None:
    """Only the name of ``keep`` leads to it, as for ``db.scalar(1)`` in its place, and it names what it calls."""
    store = "class Store:\n    def keep(self, db):\n        get = db.scalar\n        return get(1)\n"
    route = "@router.get('/')\ndef route(session: Session, stores):\n    stores.keep(session)\n    session.scalar(1)\n"
    a = source_analysis(tmp_path, f"{store}{route}")
    assert (blocked(a), codes(a)) == ([("db.scalar", "CV022")], ["CV022"])


def test_what_enters_a_manager_that_has_to_change(tmp_path: Path) -> None:
    """In a second run the entry of the manager speaks for it: it has one again once the manager is an async one."""
    source = (
        "from contextlib import contextmanager\nengine = create_engine(1)\n@contextmanager\ndef work():\n"
        "    with create_session(engine) as s:\n        yield s\n"
        "async def alone():\n    with create_session(engine) as s:\n        s.scalar(1)\n"
        "class Base:\n    def __init__(self, session: Session):\n        self.session = session\n"
        "    def run(self):\n        again(lambda: self.session).scalar(1)\n        with work() as s:\n"
        "            s.scalar(1)\ndef again(make):\n    return make()\n"
    )
    assert "CV022" in codes(source_analysis(tmp_path, source))


@pytest.mark.parametrize(
    ("source", "places"),
    [
        (GO, []),
        (f"{GO}def script():\n    asyncio.run(go(create_async_session(1)))\n", []),
        (f"{GO}async def main():\n    await go(create_session(engine))\n", ["go(create_session(engine))"]),
        (f"{GO.replace('sync(s)', 'made(s)')}{IN_SCRIPT.format('asyncio.run(go(s))')}\n", []),
        (f"{GO.replace('sync(s)', 'sync(made(s))')}{IN_SCRIPT.format('asyncio.run(go(s))')}\n", []),
        (f"{SHOW}{GO.replace('await sync', 'await show')}{MADE.replace('sync(', 'go(').format('s')}", []),
        # what async code runs too has a finding of its own, and a wrapper for coroutine functions does not run
        (f"def go(s: Session):\n    (lambda: sync(s))()\n{ROUTE}go(session)\n{IN_SCRIPT.format('go(s)')}\n", []),
        (f"{BY_KIND}def go(s):\n    return load(s)\n{IN_SCRIPT.format('go(s)')}\n", []),
        # one entry, where the session is given to what awaits it, or where the script gives both
        (f"{HANDS_ON}{IN_SCRIPT.format('run(s)')}\n", ["sync(s)"]),
        (f"{GO}{IN_SCRIPT.format('asyncio.run(sync(s))')}\n        asyncio.run(go(s))\n", ["sync(s)", "go(s)"]),
        # what `partial` makes gives a coroutine when it is called: of one that is dropped, that is what is said
        (IN_SCRIPT.format("later = partial(sync, s)\n        asyncio.run(later())\n"), ["sync"]),
        (IN_SCRIPT.format("asyncio.run(partial(sync, s)())\n"), ["sync"]),
        (IN_SCRIPT.format("later = partial(sync, s)\n        later()\n"), ["sync"]),
        (IN_SCRIPT.format("later = partial(sync, s)\n        asyncio.run(later())\n        later()\n"), ["sync"]),
        # what is kept is not run with it, or with another one
        (f"JOBS = {{'a': sync}}\n{IN_SCRIPT.format('made(JOBS, s)')}\n", []),
        (f"JOBS = {{'a': sync}}\n{ROUTE}return JOBS['a'](session)\n{IN_SCRIPT.format('s.scalar(1)')}\n", []),
        # the route gives an async one
        (f"{GO}{ROUTE}return go(session)\n{IN_SCRIPT.format('asyncio.run(go(s))')}\n", ["go(s)"]),
    ],
)
def test_where_a_session_that_is_given_on_has_an_entry(tmp_path: Path, source: str, places: list[str]) -> None:
    """Only a session that is sync for certain, and that reaches a function which awaits something on it, has one."""
    a = source_analysis(tmp_path, f"from kwik.database import create_async_session\n{ENGINES}{SYNC}{source}")
    assert (blocked(a), codes(a)) == ([(place, "CV022") for place in places], ["CV022"] * bool(places))


WITH_ENGINE = "async def go(e):\n    with create_session(e) as s:\n        s.scalar(1)\n"
JOB = (
    "class Job:\n    def __init__(self, e):\n        self.e = e\n    async def go(self):\n"
    "        with session_scope(engine=self.e) as s:\n            s.scalar(1)\n"
)
WITH_SCOPE = "async def go(old):\n    with session_scope(session=old) as s:\n        s.scalar(1)\n"
MAKES = f"{USED}def make(e{{}}) -> Session:\n    return create_session(e)\n{ROUTE}make(engine).flush()\n"
MAKES += "def script():\n    return make(create_engine(1))\n"
GIVES_ENGINE = [
    (f"{WITH_ENGINE}def script():\n    asyncio.run(go(create_engine(1)))\n", "go(create_engine(1))", "script"),
    (f"{WITH_ENGINE}def script():\n    anyio.run(go, create_engine(1))\n", "go", "script"),
    (
        f"{WITH_ENGINE}async def main():\n    e = create_engine(1)\n    await go(e)\nasyncio.run(main())\n",
        "go(e)",
        "main",
    ),
    (f"{WITH_ENGINE}engine = create_engine(1)\nasync def main():\n    await go(engine)\n", "go(engine)", "main"),
    (
        f"{WITH_ENGINE}def run(e):\n    asyncio.run(go(e))\ndef script():\n    run(create_engine(1))\n",
        "run(create_engine(1))",
        "script",
    ),
    (f"{JOB}def script():\n    asyncio.run(Job(create_engine(1)).go())\n", "Job(create_engine(1)).go()", "script"),
    (f"{WITH_SCOPE}def script():\n    asyncio.run(go(create_session(1)))\n", "go(create_session(1))", "script"),
    # another caller gives an async one
    *((MAKES.format(annotation), "make(create_engine(1))", "script") for annotation in ("", ": Engine")),
    (
        f"{USED}{WITH_ENGINE}{ROUTE}return go(engine)\ndef script():\n    asyncio.run(go(create_engine(1)))\n",
        "go(create_engine(1))",
        "script",
    ),
]


@pytest.mark.parametrize(("source", "place", "giver"), GIVES_ENGINE)
def test_code_that_gives_a_sync_engine_to_a_rewritten_factory(
    tmp_path: Path, source: str, place: str, giver: str
) -> None:
    """Nothing in the function says what the engine is, and it makes an async session with it from now on."""
    a = source_analysis(tmp_path, f"{ENGINES if 'engine)' in source else ''}{source}")
    assert (blocked(a), codes(a)) == ([(place, "CV022")], ["CV022"])
    [entry] = a.entries
    assert f"`app.m.{giver}` gives " in entry.message
    assert "`kwik.database.create_async_engine`" in (entry.fix or "")


@pytest.mark.parametrize(
    ("source", "made"),
    [
        (f"{WITH_ENGINE}def script():\n    asyncio.run(go(eng))\n", "create_session(e)"),
        (f"{WITH_ENGINE}def run(e):\n    asyncio.run(go(e))\ndef script():\n    run(eng)\n", "create_session(e)"),
        (f"{WITH_SCOPE}def script():\n    asyncio.run(go(Session(eng)))\n", "session_scope(session=old)"),
    ],
)
def test_a_factory_that_gets_what_no_conversion_changes(tmp_path: Path, source: str, made: str) -> None:
    """It stays sync, so the script works as before, and the factory has the one entry, and none where it is given."""
    a = source_analysis(tmp_path, source)
    assert (blocked(a)[0], codes(a), a.factory_sites) == ((made, "CV020"), ["CV020"], {})


def test_a_test_that_gives_a_sync_session_to_a_rewritten_factory(tmp_path: Path) -> None:
    """The call has a record already, for the function that it calls, and gets no second one."""
    go = "    def go(self):\n        with session_scope(session=self.s) as t:\n            t.scalar(1)\n"
    repo = f"class Repo:\n    def __init__(self, s):\n        self.s = s\n{go}class More(Repo):\n{go}"
    repo += "def pick(s: Session) -> Repo:\n    return More(s)\n"
    test = "from app.m import eng, pick\nfrom sqlalchemy.orm import Session\n"
    write(tmp_path / "tests/test_m.py", f"{test}\n\ndef test_go():\n    pick(Session(eng)).go()\n")
    a = source_analysis(tmp_path, f"{repo}{ROUTE}pick(session).go()\n")
    places = [text for text, _ in blocked(a)]
    assert (codes(a), len(places)) == (["CV054"], len(set(places)))


@pytest.mark.parametrize(
    "source",
    [
        f"{WITH_ENGINE}def script():\n    asyncio.run(go(create_async_engine(1)))\n",
        f"{WITH_ENGINE}def script(e):\n    asyncio.run(go(e))\n",
        f"{WITH_ENGINE}async def main(e: AsyncEngine):\n    await go(e)\n",
        f"{JOB}async def main(job: Job):\n    await job.go()\n",
        f"{WITH_ENGINE}async def log(e, n):\n    print(e)\n    await go(n)\nasyncio.run(log(eng, 1))\n",
        "def go(e):\n    with create_session(e) as s:\n        s.scalar(1)\ndef script():\n    go(create_engine(1))\n",
        f"{WITH_SCOPE}async def main(app):\n    await go(app.state.SessionLocal())\n",
    ],
)
def test_code_that_gives_an_engine_as_it_should(tmp_path: Path, source: str) -> None:
    """The engine is an async one, or may be, or nothing async is made with it."""
    a = source_analysis(tmp_path, f"from sqlalchemy.ext.asyncio import AsyncEngine, create_async_engine\n{source}")
    assert (a.blocked, a.entries) == ((), ())


def test_sync_code_that_starts_what_becomes_a_coroutine(tmp_path: Path) -> None:
    """The coroutine is run as before, but by a function that needs an async session now: also in the next run."""
    start = "async def notify(n):\n    return n\ndef start(s: Session):\n    s.flush()\n    return notify(1)\n"
    source = f"{start}{ROUTE}return start(session)\ndef run(s: Session):\n    asyncio.run(start(s))\n"
    a = source_analysis(tmp_path, source)
    assert (names(a), blocked(a)) == ({"route", "start"}, [("start(s)", "CV022")])
    assert "`app.m.run` gives `app.m.start` a sync engine or session" in a.entries[0].message


def test_a_main_block_that_gives_its_session_to_a_coroutine(tmp_path: Path) -> None:
    """It has one entry, whatever it gives to how many functions."""
    main = "if __name__ == '__main__':\n    s = create_session(create_engine(1))\n"
    main += "    asyncio.run(sync(s))\n    asyncio.run(more(s))\n"
    a = source_analysis(tmp_path, f"{SYNC}{SYNC.replace(' sync(', ' more(')}{main}")
    [entry] = a.entries
    assert entry.code == "CV022"
    assert "`app.m` gives `app.m.sync`, `app.m.more` a sync engine or session" in entry.message


MAIN = "async def main():\n    async with async_session_scope(session=1) as s:\n        await sync(s)\n"
WITH_SYNC_ENGINE = OF_ENGINE.replace("create_session(e).flush()", f"await {KWIK}\n    e.connect().execute(1)")


@pytest.mark.parametrize(
    "source",
    [
        SCRIPT.replace("s.commit()", "s.info").format("asyncio.run(sync(s))"),
        SCRIPT.format("asyncio.run(sync(create_async_session(1)))"),
        f"{WITH_SYNC_ENGINE}{MADE.format('create_engine(1)')}",
        f"{HANDS_ON.replace('Session', 'AsyncSession').replace('s.commit()', 'await s.commit()')}",
        f"{SYNC}{MAIN}def script():\n    asyncio.run(main())\n",
    ],
)
def test_sync_code_that_starts_a_coroutine_as_it_should(tmp_path: Path, source: str) -> None:
    """The function gets an async session, or awaits nothing on the one it gets."""
    imports = "from kwik.database import async_session_scope, create_async_session\n"
    imports += "from sqlalchemy.ext.asyncio import AsyncSession\n"
    a = source_analysis(tmp_path, f"{imports}{source}")
    assert (names(a), a.blocked, a.entries) == (set(), (), ())


OLD = "def script():\n    run(Session(eng))\n"
MORE = "async def more(s: Session):\n    await sync(s)\n"


@pytest.mark.parametrize(
    "source",
    [
        HANDS_ON,
        HANDS_ON.replace("run(s: Session)", "run(s)"),
        HANDS_ON.replace("asyncio.run(sync(s))", "anyio.run(sync, s)"),
        HANDS_ON.replace("asyncio.run(sync(s))", "def inner():\n        asyncio.run(sync(s))\n    inner()"),
        f"{HANDS_ON.replace('asyncio.run(sync(s))', 'asyncio.run(more(s))')}{MORE}",
        f"{OF_CONTEXT}def run(s: Session):\n    asyncio.run(sync(Context(session=s, user=None)))\n",
    ],
)
def test_a_coroutine_that_gets_the_session_of_sync_code(tmp_path: Path, source: str) -> None:
    """Its session is a sync one as before, and when async code calls it too, it has to be split."""
    source += OLD
    a = source_analysis(tmp_path, source)
    if "Context" not in source:  # what kwik does with a context is a coroutine whatever it has
        assert (a.await_sites, a.retyped_functions, a.blocked, a.entries) == ({}, {}, (), ())
    given = "Context(session=session, user=None)" if "Context" in source else "session"
    a = source_analysis(
        tmp_path, f"{source}@router.get('/')\nasync def route(session: Session):\n    await sync({given})\n"
    )
    assert "app.m.sync" in a.split_needed
    assert "CV020" in codes(a)


def test_a_test_that_gives_its_session_to_a_coroutine(tmp_path: Path) -> None:
    """The application is converted as if the test was not there, and the test needs an async session then."""
    source = "import asyncio\nfrom app.m import sync\nfrom sqlalchemy.orm import Session\n\n\ndef test_a():\n"
    source += "    with Session() as s:\n        asyncio.run(sync(s))\n"
    source += "\n\ndef test_b(sync_session):\n    asyncio.run(sync(sync_session))\n"
    write(tmp_path / "tests/test_m.py", source)
    a = source_analysis(tmp_path, SYNC)
    assert (awaited(a), codes(a)) == (["s.commit()"], ["CV054", "CV054"])
    assert a.sync_tests == {"tests.test_m.test_a": ("app.m.sync",), "tests.test_m.test_b": ("app.m.sync",)}


KNOWN = (
    "class Repo:\n    def __init__(self, session: Session):\n        self.session = session\n"
    "    def copy_from(self, old: Session):\n        self.session.add(old.scalar(1))\n        self.session.commit()\n"
)
RUN = "    def run(self):\n        self.copy_from(Session(eng))\n"
SERVICE = (
    "class Service:\n    def __init__(self, {0}):\n        self.size = 1\n        self.{1} = {1}\n"
    "    def copy_from(self, old: Session):\n        old.flush()\n        self.{1}.session.commit()\n"
)
BOOKS = "class Books:\n    def copy(self, ctx: Context, old: Session):\n        ctx.session.add(old.scalar(1))\n"


FROM_OLD = "{}.copy_from(Session(eng))\n"


@pytest.mark.parametrize(
    ("source", "use", "name", "given"),
    [
        (f"{KNOWN}{RUN}", "r: Repo):\n    r.run()\n", "Repo.copy_from", "self.session"),
        (KNOWN, f"r: Repo):\n    {FROM_OLD.format('r')}", "Repo.copy_from", "r.session"),
        (f"{KNOWN}class More(Repo): ...\n", f"r: More):\n    {FROM_OLD.format('r')}", "Repo.copy_from", "r.session"),
        (
            f"{KNOWN}{RUN}".replace("def copy", "async def copy"),
            "r: Repo):\n    r.run()\n",
            "Repo.copy_from",
            "self.session",
        ),
        (
            f"{KNOWN}def copy(repo: Repo, old: Session):\n    repo.session.add(old.scalar(1))\n",
            "r: Repo):\n    copy(r, old=Session(eng))\n",
            "copy",
            "r.session",
        ),
        (BOOKS, "ctx: Context):\n    Books().copy(ctx, Session(eng))\n", "Books.copy", "ctx.session"),
        (
            f"{KNOWN}{SERVICE.format('repo: Repo', 'repo')}",
            f"s: Service):\n    {FROM_OLD.format('s')}",
            "Service.copy_from",
            "s.repo.session",
        ),
        (
            SERVICE.format("ctx: Context", "ctx"),
            f"s: Service):\n    {FROM_OLD.format('s')}",
            "Service.copy_from",
            "s.ctx.session",
        ),
        (
            SERVICE.format("ctx: Context", "ctx"),
            f"ctx: Context):\n    {FROM_OLD.format('Service(ctx)')}",
            "Service.copy_from",
            "Service(ctx).ctx.session",
        ),
    ],
)
def test_an_object_that_only_its_class_gives_an_async_session(
    tmp_path: Path, source: str, use: str, name: str, given: str
) -> None:
    """It counts like one that is made in sight: with a sync session next to it, the call gives one of each."""
    a = source_analysis(tmp_path, f"{source}def use({use}{ROUTE}use(made())\n")
    assert f"app.m.{name}" in a.split_needed
    [entry] = a.entries
    assert (entry.code, "from one call in" in entry.message) == ("CV020", True)
    assert f"`Session(eng)` is sync, and `{given}` is async" in entry.message
    assert {code for _, code in blocked(a)} == {"CV020"}


REPLACED = (
    "class Log:\n    def flush(self): return 'log'\nclass Repo:\n"
    "    def __init__(self, session: Session): self.session = session\n    def store(self): return self.session\n"
    "    def save(self): return self.store().flush()\n"
)


@pytest.mark.parametrize(
    "place",
    [
        "class Muted:\n    def store(self): return Log()\nclass Quiet(Muted, Repo): ...\n",
        "class Quiet(Repo):\n    store = lambda self: Log()\n",
        "class Quiet(Repo):\n    store = Log\n",
        "class Quiet(Repo):\n    def store(self): return Log()\n",
    ],
)
def test_a_session_that_a_subclass_replaces(tmp_path: Path, place: str) -> None:
    """The call is not awaited, since some object of the family has no coroutine there, and it is reported."""
    a = source_analysis(tmp_path, f"{REPLACED}{place}{ROUTE}session.flush()\n    Quiet(session).save()\n")
    assert ("self.store().flush()" in awaited(a), set(codes(a)) & {"CV021", "CV022"}) == (False, {"CV022"})


GIVING = (
    "class Fake:\n    def scalar(self, x): return x\nclass Unit:\n"
    "    def __init__(self, session: Session): self.session = session\n    def __enter__(self){}: return self.session\n"
    "    def __exit__(self, *_): ...\n    def own(self):\n        with self as s: s.scalar(1)\n"
    "def given(unit: Unit):\n    with unit as s: s.scalar(1)\n"
    "def inline(session: Session):\n    with Unit(session) as s: s.scalar(1)\n"
    "def kept(session: Session):\n    unit = Unit(session)\n    with unit as s: s.scalar(1)\n"
)
GIVEN = f"{ROUTE}given(Unit(session)), inline(session), kept(session), Unit(session).own()\n"


@pytest.mark.parametrize("annotation", ["", " -> Session"])
def test_a_session_that_an_object_gives_where_it_is_entered(tmp_path: Path, annotation: str) -> None:
    """The first conversion knows it, as the second does by the class that the first one writes."""
    a = source_analysis(tmp_path, f"{GIVING.format(annotation)}{GIVEN}")
    assert names(a) == {"route", "given", "inline", "kept", "Unit.own"}
    assert awaited(a).count("s.scalar(1)") == len(names(a)) - 1
    assert codes(a) == []


def test_an_object_whose_method_has_another_name_as_well(tmp_path: Path) -> None:
    """What ``with`` gives is not known then, in the second conversion as in the first."""
    source = (
        GIVING.format("")
        .replace("def __enter__(self)", "def open(self)")
        .replace("    def __exit__", "    __enter__ = open\n    def __exit__")
    )
    a = source_analysis(tmp_path, f"{source}{ROUTE}session.flush()\n    given(Unit(session))\n")
    assert "s.scalar(1)" not in awaited(a)


@pytest.mark.parametrize(
    ("more", "code"),
    [
        ("class Quiet(Unit):\n    def __enter__(self): return Fake()\n", "CV022"),
        ("def main(): given(Unit(Session(eng)))\n", "CV020"),
        ("class Opened(Unit):\n    def open(self): return Fake()\n    __enter__ = open\n", "CV022"),
    ],
)
def test_an_object_that_may_give_something_else_where_it_is_entered(tmp_path: Path, more: str, code: str) -> None:
    """Nothing is awaited then, and there is an entry."""
    a = source_analysis(tmp_path, f"{GIVING.format('')}{more}{ROUTE}session.flush()\n    given(Unit(session))\n")
    assert ("s.scalar(1)" in awaited(a), code in codes(a)) == (False, True)


@pytest.mark.parametrize(
    "init",
    [
        "        self.session = Session(eng)\n",
        "        self.session = made()\n",
        "        self.other: Other = made()\n        self.session = Session(eng)\nclass Other:\n    old: 'Repo'\n",
    ],
)
def test_an_object_whose_class_has_no_async_session(tmp_path: Path, init: str) -> None:
    """The function is on the sync side alone, also when the classes lead to each other."""
    source = "class Repo:\n    def copy_from(self, old: Session):\n        self.session.add(old.scalar(1))\n"
    source += f"    def __init__(self):\n{init}{ROUTE}session.flush()\n    use(made())\n"
    a = source_analysis(tmp_path, f"{source}def use(repo: Repo):\n    repo.copy_from(Session(eng))\n")
    assert (names(a), a.pinned) == ({"route"}, {"app.m.Repo.copy_from": "app.m.use"})
    assert (a.blocked, a.entries) == ((), ())


UNIT = (
    "class Unit:\n    def __init__(self, session: Session):\n        self.session = session\n"
    "    def run(self):\n        self.session.flush()\n        self.copy(Session(eng))\n"
)


COPY_OLD = "def copy(self, old: Session):\n        "


@pytest.mark.parametrize(
    "methods",
    [
        [f"{COPY_OLD}return old.scalar(1)\n"],
        [
            f"{COPY_OLD}self.rows = old.scalar(1)\n        return self.name, self.other(old)\n",
            "def other(self, old: Session):\n        old.flush()\n",
        ],
        ["@staticmethod\n", "def copy(old: Session):\n        return old.scalar(1)\n"],
        ["@classmethod\n", "def copy(cls, old: Session):\n        return old.scalar(1)\n"],
        [
            f"{COPY_OLD}with self.archive() as s:\n            self.write(s)\n",
            "def archive(self):\n        return Session(eng)\n",
            "def write(self, s: Session):\n        s.flush()\n",
        ],
    ],
)
def test_a_sync_session_that_a_method_uses_alone(tmp_path: Path, methods: list[str]) -> None:
    """That its object has an async one as well is no matter: the method stays sync, and is right."""
    copy = "".join(f"    {method}" for method in methods)
    a = source_analysis(tmp_path, f"{UNIT}{copy}{ROUTE}Unit(session).run()\n")
    assert (names(a), a.entries, a.split_needed) == ({"Unit.run", "route"}, (), {})
    assert awaited(a) == ["self.session.flush()", "Unit(session).run()"]
    # So is the sync session of an object with one of each.
    both = "class Both:\n    def __init__(self, session: Session, old: Session):\n        self.session = session\n"
    both += "        self.old = old\n    def go(self):\n        self.old.flush()\n"
    a = source_analysis(tmp_path, f"{both}{ROUTE}session.flush()\n    Both(session, Session(eng)).go()\n")
    assert (names(a), a.entries) == ({"route"}, ())
    # And a function that gets a context for something else.
    count = "def count(ctx: Context, old: Session):\n    return old.scalar(ctx.user)\n"
    a = source_analysis(tmp_path, f"{count}{ROUTE}session.flush()\n    count(ctx, Session(eng))\n")
    assert (names(a), a.entries) == ({"route"}, ())


@pytest.mark.parametrize(
    "methods",
    [
        [f"{COPY_OLD}self.session.add(old.scalar(1))\n        self.session.commit()\n"],
        [f"{COPY_OLD}db = self.session\n        db.scalar(old.scalar(1))\n"],
        [
            f"{COPY_OLD}self.save(old.scalar(1))\n",
            "def save(self, row):\n        self.keep(row)\n",
            "def keep(self, row):\n        self.session.scalar(row)\n",
        ],
        [
            f"{COPY_OLD}self.db.scalar(old.scalar(1))\n",
            "@property\n",
            "def db(self) -> Session:\n        return self.session\n",
        ],
        [
            f"{COPY_OLD}self.get().scalar(old.scalar(1))\n",
            "def get(self) -> Session:\n        return self.session\n",
        ],
        [f"{COPY_OLD}def save(row):\n            self.session.scalar(row)\n        save(old.scalar(1))\n"],
        [f"{COPY_OLD}old.flush()\n        keep(self)\n"],
    ],
)
def test_a_sync_session_next_to_the_one_of_the_object(tmp_path: Path, methods: list[str]) -> None:
    """The method, or something it calls, takes the async one out of the object: it needs one of each."""
    copy = "".join(f"    {method}" for method in methods)
    keep = "def keep(unit: Unit):\n    unit.session.flush()\n"
    a = source_analysis(tmp_path, f"{UNIT}{copy}{keep}{ROUTE}Unit(session).run()\n")
    assert "CV020" in codes(a)
    assert "`Session(eng)` is sync, and `self.session` is async" in a.entries[0].message
    # A context is one that a coroutine of kwik takes its session from.
    get = "def get(ctx: Context, old: Session):\n    old.flush()\n    return crud_users.get(entity_id=1, context=ctx)\n"
    a = source_analysis(tmp_path, f"{get}{ROUTE}get(ctx, Session(eng))\n")
    assert codes(a) == ["CV020"]


def test_classes_that_have_each_other(tmp_path: Path) -> None:
    """The session of one of them is found from the other."""
    source = f"{KNOWN}    def pair(self):\n        self.unit = Unit(self)\n"
    source += "class Unit:\n    def __init__(self, repo: Repo):\n        self.repo = repo\n"
    source += f"{ROUTE}use(made())\ndef copy(unit: Unit, old: Session):\n    unit.repo.session.commit()\n"
    a = source_analysis(tmp_path, f"{source}def use(unit: Unit):\n    copy(unit, Session(eng))\n")
    assert blocked(a) == [("unit.repo.session.commit()", "CV020")]
    assert "`unit.repo.session` is async" in a.entries[0].message
    # Each object is made with the other one.
    source = "class Repo:\n    def __init__(self):\n        self.unit = Unit(self, made())\n"
    source += "class Unit:\n    def __init__(self, repo: Repo, session: Session):\n        self.repo = repo\n"
    source += f"        self.session = session\n{ROUTE}use(made())\ndef copy(repo: Repo, old: Session):\n"
    source += "    repo.unit.session.commit()\ndef use(repo: Repo):\n    copy(repo, Session(eng))\n"
    assert blocked(source_analysis(tmp_path, source)) == [("repo.unit.session.commit()", "CV020")]


def test_a_closure_with_an_object_that_its_outer_function_gets(tmp_path: Path) -> None:
    """What the callers of the outer function give decides whether the session of the object is async."""
    source = "class Repo:\n    def __init__(self, session: Session):\n        self.session = session\n"
    source += "    def go(self):\n        self.session.flush()\n"
    source += "def outer(repo: Repo):\n    def inner():\n        repo.go()\n    return Depends(inner)\n"
    sync, own = "def script():\n    outer(Repo(Session(eng)))\n", f"{ROUTE}outer(Repo(session))\n"
    a = source_analysis(tmp_path, f"{source}{own}")
    assert (names(a), a.blocked) == ({"Repo.go", "outer.<locals>.inner"}, ())
    a = source_analysis(tmp_path, f"{source}{sync}")
    assert (names(a), a.blocked) == (set(), ())
    a = source_analysis(tmp_path, f"{source}{sync}{own}")
    assert (names(a), blocked(a)) == (set(), [("self.session.flush()", "CV020")])


CLIENT = "def client(app, session: Session):\n    {}def override() -> Session:\n{}    return override\n"
USES = "        session.scalar(1)\n        read(session)\n        {} session\n"


@pytest.mark.parametrize("keyword", ["", "async "])
@pytest.mark.parametrize("ending", ["return", "yield"])
def test_a_closure_with_the_session_of_a_sync_function(tmp_path: Path, keyword: str, ending: str) -> None:
    """Where the closure runs says nothing of what the callers of the function around it give."""
    source = f"{READ}{CLIENT.format(keyword, USES.format(ending))}"
    a = source_analysis(tmp_path, f"{source}def go(app):\n    x = Depends(client(app, Session(eng)))\n")
    assert (a.to_async, a.await_sites, a.retyped_functions, a.blocked) == (frozenset(), {}, {}, ())
    assert set(a.pinned) == {"app.m.client", "app.m.read"}
    # Of one with a session of either kind, no ``await`` is right.
    a = source_analysis(tmp_path, f"{source}{ROUTE}x = client(1, Session(eng)), Depends(client(1, session))\n")
    assert {"app.m.client", "app.m.read"} <= a.split_needed.keys()
    assert ("session.scalar(1)", "CV020") in blocked(a)
    assert "client.<locals>.override" not in retyped(a)


def test_a_closure_of_a_function_that_converted_code_calls(tmp_path: Path) -> None:
    """The code is on the async side also when no root is known to lead to it."""
    source = "def held(session: Session):\n    def inner():\n        return session.scalar(1)\n    return inner\n"
    source += "def go():\n    held(Session(eng))()\n"
    for body in (KWIK, "session.flush()"):
        used = f"def f(session: Session):\n    {body}\n    held(session)()\n"
        used += f"def g(session: Session):\n    {KWIK}\n    f(session)\n"
        a = source_analysis(tmp_path, f"{source}{used}")
        assert "f" in names(a)
        assert a.split_needed["app.m.held"][1] == "app.m.go"
        assert ("session.scalar(1)", "CV020") in blocked(a)
    assert source_analysis(tmp_path, f"{source}{used.replace(KWIK, '1')}").blocked == ()


def test_a_closure_that_only_an_overridden_method_leads_to(tmp_path: Path) -> None:
    """The method is converted with the one that overrides it, and what it calls is on both sides then."""
    source = (
        f"{READ}def held(session: Session):\n    def inner():\n        return read(session)\n    return inner()\n"
        "class Base:\n    def __init__(self, session: Session):\n        self.session = session\n"
        "    def run(self):\n        return held(self.session)\n"
        "    @property\n    def size(self):\n        return held(Session(eng))\n"
        "class Left(Base):\n    def run(self):\n        return self.session.scalar(2)\n"
    )
    a = source_analysis(tmp_path, f"{source}{ROUTE}return Left(session).run()\n")
    assert names(a) == {"Base.run", "Left.run", "route"}
    assert a.split_needed.keys() == {"app.m.read", "app.m.held", "app.m.held.<locals>.inner"}
    assert codes(a) == ["CV020"] * len(a.split_needed)


def test_a_closure_that_gives_its_session_to_an_untyped_function(tmp_path: Path) -> None:
    """That one has a sync session then, and an async one when both sides call the function around the closure."""
    source = (
        "def loose(db):\n    db.flush()\ndef client(session: Session):\n    def override():\n        loose(session)\n"
    )
    source += "    return Depends(override)\ndef go():\n    client(Session(eng))\n"
    assert source_analysis(tmp_path, source).blocked == ()
    assert blocked(source_analysis(tmp_path, f"{source}{ROUTE}client(session)\n")) == [("db.flush()", "CV022")]


def test_a_closure_with_a_session_that_is_sync_in_the_outer_function(tmp_path: Path) -> None:
    """The closure is a coroutine for another reason, and its own sessions are async all the same."""
    source = (
        "def outer(session: Session):\n    old = Session(eng)\n    def override(more: Session):\n"
        f"        {KWIK}\n        old.flush()\n        more.flush()\n        session.flush()\n"
        "    return Depends(override)\n"
    )
    a = source_analysis(tmp_path, source)
    assert awaited(a) == [KWIK, "more.flush()", "session.flush()"]


# -- containers ------------------------------------------------------------------------------------------------


@pytest.mark.parametrize(
    "body",
    [
        "for s in (session, other):\n        s.flush()",
        "for n, s in enumerate([session, other]):\n        s.flush()",
        "for s, t in zip([session], [other]):\n        s.flush()",
        "for _, s in {'a': session}.items():\n        s.flush()",
        "for s in list({'a': session}.values()):\n        s.flush()",
        "both = [session]\n    both.append(other)\n    for s in both:\n        s.flush()",
        "both = []\n    both.extend([session])\n    for s in both + [other]:\n        s.flush()",
        "both = {}\n    both['a'] = session\n    for s in both.values():\n        s.flush()",
        "[s.flush() for s in [session, *[other]] if s]",
        "for s in [x for x in (session, other)]:\n        s.flush()",
        "both = session, other\n    s = both[0]\n    s.flush()",
        "both = [session, other]\n    for s in both[1:]:\n        s.flush()",
        "s, t = session, Session(eng)\n    s.flush()\n    t.flush()",
        "t, *rest = [other, session]\n    s = rest[0]\n    s.flush()",
        "s = next(iter([session]))\n    s.flush()",
        "(s, n), t = (session, 1), Session(eng)\n    s.flush()\n    t.flush()",
        "match session:\n        case s:\n            s.flush()",
    ],
)
def test_a_session_in_a_container(tmp_path: Path, body: str) -> None:
    """An item is what was put in it."""
    a = source_analysis(tmp_path, f"@router.get('/')\ndef route(session: Session, other: Session):\n    {body}\n")
    assert (awaited(a), a.blocked) == (["s.flush()"], ())


@pytest.mark.parametrize("item", ["Session(eng)", "made()"])
def test_a_container_with_other_items_in_a_function_of_both_sides(tmp_path: Path, item: str) -> None:
    """The function needs a version for each side, although no ``await`` in it is certain."""
    source = f"def use(session: Session):\n    for s in (session, {item}):\n        s.flush()\n{ROUTE}use(session)\n"
    kept = "from app.m import use\ndef report(session):\n    use(session)\n"
    a = source_analysis(tmp_path, source, kept=kept)
    assert a.split_needed == {"app.m.use": ("app.m.route", "app.kept.report")}
    assert (blocked(a), codes(a)) == ([("s.flush()", "CV020")], ["CV020"])
    a = source_analysis(tmp_path, source.replace("use(session)\n", "session.info\n"), kept=kept)
    assert (a.split_needed, a.blocked) == ({}, ())


@pytest.mark.parametrize(
    ("body", "reason"),
    [
        ("for s in (session, Session(eng)):\n        s.flush()", "a sync one from one of its sources"),
        ("for s in (session, made()):\n        s.flush()", "which its sources do not settle"),
        ("for s in [session] if made() else made():\n        s.flush()", "which its sources do not settle"),
        ("*rest, s = (1, 2, session)\n    s.flush()", "which its sources do not settle"),
        ("both = [Session(eng)]\n    both.append(session)\n    both[0].flush()", "a sync one from one of its sources"),
    ],
)
def test_a_container_with_other_items_too(tmp_path: Path, body: str, reason: str) -> None:
    """What none of them is certain to be is reported once."""
    a = source_analysis(tmp_path, f"{ROUTE}{body}\n    session.flush()\n")
    assert awaited(a) == ["session.flush()"]
    assert codes(a) == ["CV022"]
    assert reason in a.entries[0].message


SESSIONS = (
    "from typing import Optional\ndef use(*args: Session, **more: Session):\n"
    "    args[0].flush()\n    more['a'].flush()\n"
    "def each(all: list[Session], pair: 'tuple[Session, int] | None', by: dict[str, Session]):\n"
    "    for s in all:\n        s.flush()\n    s, n = pair\n    s.flush()\n    by['a'].flush()\n"
    "def new() -> tuple[Session, int]:\n    return create_session(engine), 1\n"
    "def mixed() -> tuple[Session, Session]:\n    return create_session(engine), Session(eng)\n"
    "class Box:\n    def __init__(self, all: list[Session]):\n        self.all: list[Session] = all\n"
    "    def go(self):\n        for s in self.all:\n            s.flush()\n"
)


def test_the_annotations_of_containers(tmp_path: Path) -> None:
    """They change when all of the sessions in them are async, and say what the items are."""
    a = source_analysis(
        tmp_path,
        (
            f"{ENGINES}{SESSIONS}{ROUTE}use(session, a=session)\n    each([session], (session, 1), {{'a': session}})\n"
            "    s, n = new()\n    s.flush()\n    Box([session]).go()\n    t, u = mixed()\n"
            "    t.flush()\n    u.flush()\n"
        ),
    )
    assert names(a) == {"use", "each", "Box.go", "route"}
    assert a.blocked == ()
    assert "u.flush()" not in awaited(a)
    assert retyped(a) == {
        "use": ("args", "more"),
        "each": ("all", "by", "pair"),
        "new": ("return",),
        "Box.__init__": ("all",),
        "route": ("session",),
    }


@pytest.mark.parametrize("annotation", ["list[Session] | type[{}]", "list[Session] | Callable[[{}], None]"])
def test_an_annotation_that_names_a_class_for_something_else(tmp_path: Path, annotation: str) -> None:
    """What is a class or a function is no session: once the others are async, the annotation is right."""
    more = "from collections.abc import Callable\nfrom sqlalchemy.ext.asyncio import AsyncSession\n"
    used = f"def use(x: {annotation.format('Session')}):\n    for s in x:\n        s.flush()\n{ROUTE}use([session])\n"
    a = source_analysis(tmp_path / "one", more + used)
    assert (awaited(a), retyped(a)) == (["s.flush()", "use([session])"], {"use": ("x",), "route": ("session",)})
    changed = used.replace("list[Session]", "list[AsyncSession]").replace("session: Session", "session: AsyncSession")
    assert retyped(source_analysis(tmp_path / "two", more + changed)) == {}


PAIR = (
    "from collections.abc import Iterator\nfrom sqlalchemy import Connection\n"
    "class Box:\n    pair: tuple[Session, Engine]\n    def __init__(self, pair):\n        self.pair = pair\n"
    "    def go(self):\n        self.pair[0].flush()\n"
)


@pytest.mark.parametrize(
    ("annotation", "is_listed"),
    [
        ("tuple[Session, Engine]", False),
        ("tuple[Session, Connection]", False),
        ("'tuple[Session, int, Engine] | None'", False),
        ("tuple[Session, list[Engine]]", False),
        ("tuple[tuple[Session, Engine], int]", False),
        ("list[tuple[Session, Engine]]", False),
        ("dict[str, Session] | list[Engine]", False),
        ("dict[str, Session] | list[Session]", True),
        ("tuple[Session, list[Session]]", True),
        ("list[tuple[int, Session]]", True),
    ],
)
def test_the_annotation_of_a_container_with_something_else(tmp_path: Path, annotation: str, *, is_listed: bool) -> None:
    """It changes as a whole, so each object of one of the classes in it has to be async."""
    body = "    first = both[0]\n    first.flush()\n    session.flush()\n"
    source = f"{ENGINES}{PAIR}def use(both: {annotation}, session: Session):\n{body}{ROUTE}use(made(), session)\n"
    a = source_analysis(tmp_path, source)
    assert retyped(a)["use"] == (("both", "session") if is_listed else ("session",))


@pytest.mark.parametrize(
    ("engine", "is_listed"),
    [("engine", True), ("eng", False), ("made()", False), ("session.get_bind()", False)],
)
def test_the_annotation_of_a_session_with_its_engine(tmp_path: Path, engine: str, *, is_listed: bool) -> None:
    """What a function gives says of each what it is."""
    body = "session = create_session(engine)\n   "
    returned = f"def new() -> tuple[Session, Engine]:\n    {body} return session, {engine}\n"
    yielded = f"def one() -> Iterator[tuple[Session, Engine]]:\n    {body} yield session, {engine}\n"
    used = f"{ROUTE}s, e = new()\n    s.flush()\n    Box((session, {engine})).go()\n"
    used += "@router.get('/two')\ndef two(both=Depends(one)):\n    both[0].flush()\n"
    a = source_analysis(tmp_path, f"{ENGINES}{PAIR}{returned}{yielded}{USED}{used}")
    assert {name for name, found in retyped(a).items() if "return" in found} == ({"new", "one"} if is_listed else set())
    # That of the attribute is all that says what other objects of the class have.
    assert a.retyped_attributes == {}


# -- functions that are passed on ------------------------------------------------------------------------------


LOOSE = "import threading\nfrom fastapi import BackgroundTasks\ndef loose(db, n=0):\n    return db.scalar(1)\n"
WITH_TASKS = "@router.get('/')\ndef route(session: Session, tasks: BackgroundTasks, pool, loop):\n    "


@pytest.mark.parametrize(
    ("use", "code"),
    [
        ("list(map({}, [{}]))", "CV030"),
        ("list(filter({}, [{}]))", "CV030"),
        ("sorted([{1}], key={0})", "CV030"),
        ("[{1}].sort(key={0})", "CV030"),
        ("functools.reduce({}, [{}])", "CV030"),
        ("list(itertools.starmap({}, [({},)]))", "CV030"),
        ("pool.submit({}, {})", "CV030"),
        ("pool.submit({}, db={})", "CV030"),
        ("loop.run_in_executor(None, {}, {})", "CV030"),
        ("loop.run_in_executor(None, partial({}, {}))", "CV030"),
        ("threading.Thread(target={}, args=({},)).start()", "CV030"),
        ("threading.Thread(target={}, kwargs={{'db': {}}}).start()", "CV030"),
        ("threading.Timer(1, {}, [{}]).start()", "CV030"),
        ("run = partial({}, {})", "CV022"),
        ("run = partial(partial({}, db={}))", "CV022"),
        ("tasks.add_task({}, {})", "CV022"),
        ("tasks.add_task(partial({}, {}))", "CV022"),
        ("pool.submit(partial({}, n=1), {})", "CV030"),
        ("pool.map({}, [{}])", "CV022"),
    ],
)
def test_an_untyped_function_that_is_passed_on_with_a_session(tmp_path: Path, use: str, code: str) -> None:
    """What calls it gives it the session, so what it does there is no less a coroutine than after a call."""
    source = f"import itertools\n{LOOSE}{WITH_TASKS}"
    a = source_analysis(tmp_path, f"{source}{use.format('loose', 'session')}\n")
    assert blocked(a) == [("db.scalar(1)", code)]
    assert codes(a) == ["CV022"] * (code == "CV022")
    # With a sync one, there is nothing to say.
    a = source_analysis(tmp_path, f"{source}{use.format('loose', 'Session(eng)')}\n    session.flush()\n")
    assert a.blocked == ()


COMMITTING = (
    "def committing(fn):\n    def wrapper(session: Session):\n        found = fn(session)\n        session.commit()\n"
    "        return found\n    return wrapper\n"
)
GIVING_BACK = "def back(fn):\n    def wrapper(*args):\n        return fn(*args)\n    return wrapper\n"


@pytest.mark.parametrize(
    ("decorator", "names_"),
    [
        (f"{COMMITTING}@committing\n", ["session.commit()", "session.scalar(1)"]),
        (f"{GIVING_BACK}@back\n", ["session.scalar(1)"]),
        ("@wrap\n", ["session.scalar(1)"]),
        ("", ["session.scalar(1)"]),
    ],
)
def test_a_decorated_function_that_is_given_to_map(tmp_path: Path, decorator: str, names_: list[str]) -> None:
    """What it does with the session is no coroutine that anything awaits, and neither is what its wrapper does."""
    a = source_analysis(tmp_path, f"{decorator}{READ}{ROUTE}return sum(map(read, [session]))\n")
    assert blocked(a) == [(name, "CV030") for name in names_]
    assert (names(a), codes(a)) == (set(), [])


@pytest.mark.parametrize(
    ("source", "use"),
    [
        ("def go(x):\n    x.commit()\n", "for s in (session, Session(eng)):\n        go(s)"),
        ("def go(x):\n    x.commit()\n", "go(session if made() else Session(eng))"),
        ("def go(all):\n    for x in all:\n        x.commit()\n", "go([session, Session(eng)])"),
        ("def go(all):\n    x = all['a']\n    x.commit()\n", "go({'a': session, 'b': Session(eng)})"),
        # The method of the dictionary has the name of one of a session.
        ("def go(all):\n    x = all.get('a')\n    x.commit()\n", "go({'a': session, 'b': Session(eng)})"),
        ("def go(**all):\n    x = all['a']\n    x.commit()\n", "go(a=session, b=Session(eng))"),
        ("def go(x=None):\n    x = x or Session(eng)\n    x.commit()\n", "go(session)"),
        ("def go(x):\n    x.commit()\n", "for s in (session, Session(eng)):\n        go(s)\n    go(session)"),
        ("def go(y):\n    then(y)\ndef then(x):\n    x.commit()\n", "go(session or Session(eng))"),
    ],
)
def test_an_untyped_function_that_gets_an_object_of_either_kind(tmp_path: Path, source: str, use: str) -> None:
    """No ``await`` is right for both, and a type would not make it so: the finding says what the object is."""
    a = source_analysis(tmp_path, f"{source}{ROUTE}{use}\n")
    assert blocked(a) == [("x.commit()", "CV022")]
    [entry] = a.entries
    assert "a sync one from one of its sources, and an async one from another" in entry.message
    assert "keep the code of the sync one apart" in (entry.fix or "")


def test_an_untyped_function_that_enters_an_object_of_either_kind(tmp_path: Path) -> None:
    """The ``with`` and what it gives have one finding."""
    source = f"def go(x):\n    with x as s:\n        s.commit()\n{ROUTE}go(session if made() else Session(eng))\n"
    a = source_analysis(tmp_path, source)
    assert (blocked(a), codes(a)) == ([("x", "CV022"), ("s.commit()", "CV022")], ["CV022"])


def test_an_untyped_function_that_gets_an_object_that_stays_sync(tmp_path: Path) -> None:
    """Of an engine that is not rewritten, neither one is async."""
    source = "def go(x):\n    x.connect()\nengine = create_engine(1)\n"
    a = source_analysis(tmp_path, f"{source}{ROUTE}go(engine if made() else eng)\n")
    assert (a.blocked, a.entries) == ((), ())


MAKERS = (
    "from collections.abc import Callable\nfrom fastapi import Request\nfrom sqlalchemy.orm import sessionmaker\n"
    "engine = create_engine(1)\nLocal = create_session_factory(engine)\nold = sessionmaker(eng)\n"
)
COUNT = "def count({}):\n    s = make()\n    s.scalar(1)\n    s.close()\n"
OPENED = "def count(make):\n    with make() as s:\n        s.scalar(1)\n"
OUTER = "def outer(make):\n    count(make)\n"
LATE = "def late(s):\n    s.scalar(1)\n    s.close()\ndef count({}):\n    s = make()\n    late(s)\n"
USES_OF_MADE = [("s.scalar(1)", "CV022"), ("s.close()", "CV022")]


@pytest.mark.parametrize("factory", ["request.app.state.SessionLocal", "Local"])
@pytest.mark.parametrize(
    ("source", "use", "left"),
    [
        (COUNT.format("make"), "count({})", USES_OF_MADE),
        (OPENED, "count({})", [("make()", "CV022"), ("s.scalar(1)", "CV022")]),
        (COUNT.format("make"), "await asyncio.to_thread(count, {})", USES_OF_MADE),
        (f"{COUNT.format('make')}{OUTER}", "outer({})", USES_OF_MADE),
        (LATE.format("make"), "count({})", USES_OF_MADE),
        (LATE.format("make: sessionmaker"), "count({})", USES_OF_MADE),
    ],
)
def test_an_untyped_function_that_gets_a_session_factory(
    tmp_path: Path, factory: str, source: str, use: str, left: list[tuple[str, str]]
) -> None:
    """What it makes is async when the factory is: the call itself is no factory of kwik that would be rewritten."""
    start = f"{MAKERS}{source}@router.get('/')\nasync def route(request: Request):\n    await Local().flush()\n"
    a = source_analysis(tmp_path, f"{start}    {use.format(factory)}\n")
    assert (blocked(a), codes(a)) == (left, ["CV022"])
    # Of one that stays sync there is nothing to say.
    assert source_analysis(tmp_path, f"{start}    {use.format('old')}\n").blocked == ()


@pytest.mark.parametrize(
    ("source", "use"),
    [
        (COUNT.format("make"), "count(Local) + count(old)"),
        (COUNT.format("make"), "count(old)\n    count(request.app.state.SessionLocal)"),
        (f"{COUNT.format('make')}{OUTER}", "outer(old)\n    outer(Local)"),
        ("def count(s):\n    s.scalar(1)\n    s.close()\n", "count(Local()) + count(old())"),
        ("def count(s):\n    s.scalar(1)\n    s.close()\n", "count(Session(eng))\n    count(Local())"),
    ],
)
def test_an_untyped_function_that_gets_one_of_each_kind(tmp_path: Path, source: str, use: str) -> None:
    """The class of neither is right for it: its finding is that of an object of either kind."""
    start = f"{MAKERS}{source}@router.get('/')\nasync def route(request: Request):\n    await Local().flush()\n"
    a = source_analysis(tmp_path, f"{start}    {use}\n")
    assert (blocked(a), codes(a)) == (USES_OF_MADE, ["CV022"])
    # What makes the sync one is named where the code that gives it calls that.
    known = "`app.m.old`, and an async one from another source" if "old()" in use else "one of its sources, and"
    assert f"the object is a sync one from {known}" in a.entries[0].message
    assert "keep the code of the sync one apart" in (a.entries[0].fix or "")


def test_an_untyped_function_that_gets_a_session_factory_and_is_converted(tmp_path: Path) -> None:
    """The session would be closed in vain."""
    source = f"{MAKERS}{COUNT.format('make')}    {KWIK}\n@router.get('/')\ndef route(request: Request):\n"
    a = source_analysis(tmp_path, f"{source}    count(request.app.state.SessionLocal)\n")
    assert (names(a), blocked(a)) == ({"count", "route"}, USES_OF_MADE)


def test_a_session_that_is_made_where_nothing_awaits(tmp_path: Path) -> None:
    """The session is an async one there too: what another function does with it has the finding, and not the call."""
    source = f"{MAKERS}def late(s):\n    s.close()\nclass K:\n    def __init__(self):\n        self.s = Local()\n"
    a = source_analysis(tmp_path, f"{source}        late(self.s)\n{ROUTE}Local().flush()\n    K()\n")
    assert blocked(a) == [("s.close()", "CV022")]


STORE = "def store(db, x=0):\n    db.scalar(1)\n"
ON = "ALL = {}\ndef on(name):\n    def keep(fn):\n        ALL[name] = fn\n        return fn\n    return keep\n"
BUS = (
    "class Bus:\n    def __init__(self):\n        self.all = {}\n    def on(self, name, fn):\n"
    "        self.all.setdefault(name, []).append(fn)\n    def emit(self, name, db):\n"
    "        for fn in self.all[name]:\n            fn(db, 1)\nbus = Bus()\n"
)
STEPS = (
    "class Steps:\n    def __init__(self):\n        self.all = {'a': self.store}\n    def store(self, db):\n"
    "        db.scalar(1)\n    def run(self, db):\n        self.all['a'](db)\n"
)
CSV = "class Csv:\n    def store(self, db):\n        db.scalar(1)\n"
FOUND_ELSEWHERE = {
    "a table": (f"{STORE}ALL = {{'a': store}}\n", "ALL['a']({})"),
    "a table with a default": (f"{STORE}ALL = {{}}\n", "ALL.get('a', store)({})"),
    "a table with a partial": (f"{STORE}ALL = {{'a': partial(store, x=1)}}\n", "ALL['a']({})"),
    "after what a partial gives": ("def store(x, db):\n    db.scalar(1)\nALL = [partial(store, 1)]\n", "ALL[0]({})"),
    "a registry": (f"{ON}@on('a')\n{STORE}", "ALL['a']({}, 1)"),
    "a parameter": (f"{STORE}def retry(fn, db):\n    return fn(db, 1)\n", "retry(store, {})"),
    "all that a parameter is given": (f"{STORE}def retry(fn, *args):\n    return fn(*args)\n", "retry(store, {}, 1)"),
    "a bus": (f"{STORE}{BUS}bus.on('a', store)\n", "bus.emit('a', {})"),
    "a loop": (STORE, "for step in (store, made): step({})"),
    "a method of the object": (STEPS, "Steps().run({})"),
    "an object in a table": (f"{CSV}ALL = {{'a': Csv(), 'b': Csv()}}\n", "ALL['a'].store({})"),
    "a loop over objects": (f"{CSV}ALL = [Csv()]\n", "for one in ALL: one.store({})"),
    "an object that is added": (
        f"{CSV}ALL = {{}}\ndef add(one):\n    ALL['a'] = one\nadd(Csv())\n",
        "ALL['a'].store({})",
    ),
    "an object that is given": (f"{CSV}def go(one, db):\n    one.store(db)\n", "go(Csv(), {})"),
    "an object of a class in a table": (f"{CSV}ALL = {{'a': Csv}}\n", "ALL['a']().store({})"),
    "a name that is made": (
        f"{CSV}    def run(self, n, db):\n        getattr(self, f'st{{n}}')(db)\n",
        "Csv().run('ore', {})",
    ),
    "a name in the module": (STORE, "globals()['st' + name]({})"),
}


@pytest.mark.parametrize("where", FOUND_ELSEWHERE)
def test_an_untyped_function_that_code_finds_elsewhere(tmp_path: Path, where: str) -> None:
    """The call that gives it the session does not name it: what it does there is no less a coroutine."""
    source, use = FOUND_ELSEWHERE[where]
    a = source_analysis(tmp_path / "a", f"{source}{ROUTE}{use.format('session')}\n")
    [entry] = a.entries
    assert (blocked(a), entry.code) == ([("db.scalar(1)", "CV022")], "CV022")
    assert "annotate the object with its async class" in (entry.fix or "")
    # Of a sync one there is nothing to say, and no type is right for both.
    b = source_analysis(tmp_path / "b", f"{source}{ROUTE}{use.format('Session(eng)')}\n    session.flush()\n")
    assert b.blocked == ()
    both = f"{use.format('session')}\n    {use.format('Session(eng)')}"
    [entry] = source_analysis(tmp_path / "c", f"{source}{ROUTE}{both}\n").entries
    assert "keep the code of the sync one apart" in (entry.fix or "")


@pytest.mark.parametrize("where", FOUND_ELSEWHERE)
def test_an_annotation_of_a_function_that_code_finds_elsewhere(tmp_path: Path, where: str) -> None:
    """Once it is annotated, as its entry says, the next one tells to make it a coroutine and to await it there."""
    source, use = FOUND_ELSEWHERE[where]
    root = copy_converted(source_analysis(tmp_path / "a", f"{source}{ROUTE}{use.format('session')}\n"), tmp_path / "b")
    path = root / "src/app/m.py"
    text = re.sub(r"(def store\(.*?\bdb)\b", r"\1: AsyncSession", path.read_text())
    path.write_text(f"from sqlalchemy.ext.asyncio import AsyncSession\n{text}")
    [entry] = convert_analysed(root)[0].entries
    assert (entry.code, entry.severity) == ("CV021", "edit")
    assert "add it to `async_roots`, await it there" in (entry.fix or "")


IN_THREADS = {
    "to_thread": (f"{STORE}ALL = {{'a': store}}\n", "asyncio.to_thread(ALL['a'], {})"),
    "a partial": (f"{STORE}ALL = {{'a': store}}\n", "asyncio.to_thread(partial(ALL['a'], {}))"),
    "a partial in a table": (
        "def store(x, db):\n    db.scalar(1)\nALL = [partial(store, 1)]\n",
        "asyncio.to_thread(ALL[0], {})",
    ),
    "a pool": (f"{STORE}ALL = {{'a': store}}\n", "pool.submit(ALL['a'], {})"),
    "an executor of the loop": (f"{STORE}ALL = {{'a': store}}\n", "loop.run_in_executor(None, ALL['a'], {})"),
    "a thread that is started": (
        f"{STORE}ALL = {{'a': store}}\n",
        "threading.Thread(target=ALL['a'], args=({},)).start()",
    ),
    "a partial that a thread starts": (
        f"{STORE}ALL = {{'a': store}}\n",
        "threading.Thread(target=partial(ALL['a'], {})).start()",
    ),
    "a variable": (f"{STORE}ALL = {{'a': store}}\n", "one = ALL['a']; asyncio.to_thread(one, {})"),
    "an object that has it": (
        f"{STORE}class Spec:\n    def __init__(self, fn):\n        self.fn = fn\nspec = Spec(store)\n",
        "asyncio.to_thread(spec.fn, {})",
    ),
    "a parameter": (f"{STORE}def later(fn, db):\n    asyncio.to_thread(fn, db)\n", "later(store, {})"),
    "a registry": (f"{ON}@on('a')\n{STORE}", "asyncio.to_thread(ALL['a'], {})"),
    "a bus": (
        f"{STORE}{BUS.replace('fn(db, 1)', 'asyncio.to_thread(fn, db, 1)')}bus.on('a', store)\n",
        "bus.emit('a', {})",
    ),
}


@pytest.mark.parametrize("where", IN_THREADS)
def test_an_untyped_function_that_a_thread_gets_from_elsewhere(tmp_path: Path, where: str) -> None:
    """The thread calls it with the session, so what it does there is a coroutine as well."""
    source, use = IN_THREADS[where]
    route = ROUTE.replace("@router", "import threading\n@router", 1)
    a = source_analysis(tmp_path / "a", f"{source}{route}{use.format('session')}\n")
    assert (blocked(a), codes(a)) == ([("db.scalar(1)", "CV022")], ["CV022"])
    assert "annotate the object with its async class" in (a.entries[0].fix or "")
    b = source_analysis(tmp_path / "b", f"{source}{route}{use.format('Session(eng)')}\n    session.flush()\n")
    assert b.blocked == ()
    # Once it is annotated, the entry names the code that starts the thread, with a type or without one before.
    root = copy_converted(a, tmp_path / "c")
    path = root / "src/app/m.py"
    text = re.sub(r"(def store\(.*?\bdb)\b", r"\1: AsyncSession", path.read_text())
    path.write_text(f"from sqlalchemy.ext.asyncio import AsyncSession\n{text}")
    [entry] = convert_analysed(root)[0].entries
    assert (entry.code, entry.severity) == ("CV021", "edit")


@pytest.mark.parametrize(("typed", "code"), [("db", "CV022"), ("db: Session", "CV021")])
def test_a_thread_that_gives_back_a_coroutine(tmp_path: Path, typed: str, code: str) -> None:
    """The ``await`` is for the thread: it gives the coroutine, and not what that gives."""
    source = STORE.replace("(db", f"({typed}").replace("    db.", "    return db.")
    route = ROUTE.replace("def route", "async def route")
    use = "await asyncio.to_thread(ALL['a'], session)"
    a = source_analysis(tmp_path, f"{source}ALL = {{'a': store}}\n{route}return {use}\n")
    [entry] = convert_analysed(a.facts.config.root)[0].entries
    assert (entry.code, entry.severity) == (code, "edit")


ASYNC_ROUTE = "import inspect\n@router.get('/')\nasync def route(session: Session):\n    "
AWAITING = {
    "    fn(db": "    await fn(db",
    "def emit": "async def emit",
    "    db.scalar": "    return db.scalar",
    "    self.all['a'](": "    return self.all['a'](",
    "    one.store(": "    return one.store(",
    "    getattr(": "    return getattr(",
}
"""What the functions of ``FOUND_ELSEWHERE`` are when they give the coroutine to what awaits it."""


@pytest.mark.parametrize("typed", ["db", "db: AsyncSession"])
@pytest.mark.parametrize("where", FOUND_ELSEWHERE)
def test_a_function_that_gives_its_coroutine_back(tmp_path: Path, where: str, typed: str) -> None:
    """Whoever finds it elsewhere and awaits what it gives is right: there is nothing to say."""
    source, use = FOUND_ELSEWHERE[where]
    source = re.sub(r"(def store\(.*?)\bdb\b", rf"\1{typed}", source)
    source = f"from sqlalchemy.ext.asyncio import AsyncSession\n{source}"
    for before, after in AWAITING.items():
        source = source.replace(before, after)
    head, colon, call = use.format("session").rpartition(": ")
    a = source_analysis(tmp_path, f"{source}{ASYNC_ROUTE}{head}{colon}await {call}\n")
    entries = convert_analysed(a.facts.config.root)[0].entries
    assert (codes(a), a.out_of_sight, [entry.code for entry in entries]) == ([], {}, [])


@pytest.mark.parametrize(
    ("use", "expected"),
    [
        ("return await run('a', session)", []),
        ("async with asyncio.TaskGroup() as group:\n        group.create_task({})", []),
        ("await asyncio.gather({0}, {0})", []),
        ("x = {}\n    if inspect.isawaitable(x):\n        x = await x", []),
        ("{}", ["CV022"]),
        ("await {0}\n    {0}", ["CV022"]),
        ("made({})", ["CV011"]),
    ],
)
def test_what_is_done_with_a_coroutine_from_a_table(tmp_path: Path, use: str, expected: list[str]) -> None:
    """One place that drops it is enough, and one that may."""
    source = "def store(db):\n    return db.scalar(1)\nALL = {'a': store}\n"
    source += "def run(name, db):\n    return ALL[name](db)\n" if "run(" in use else ""
    use = use.format("ALL['a'](session)")
    assert codes(source_analysis(tmp_path, f"{source}{ASYNC_ROUTE}{use}\n")) == expected


THING = "class Thing:\n    async def store(self, db: AsyncSession):\n        await db.scalar(2)\n"
BY_NAME = (
    f"import inspect\nfrom sqlalchemy.ext.asyncio import AsyncSession\n{CSV}{THING}"
    "def find(items):\n    return items[0]\ndef run(x, db):\n    return x.store(db)\n"
    "async def settle(x):\n    return await x if inspect.isawaitable(x) else x\n"
)
GETS_ONE = {
    "a dependency": "x = kept\n    {}",
    "the session": "x = await session.get(Thing, 1)\n    {}",
    "a function": "x = find(kept)\n    {}",
    "a loop": "for x in await session.scalars(made(Thing)):\n        {}",
}
"""Where code has an object from whose class nothing says."""


@pytest.mark.parametrize(
    ("use", "expected"),
    [
        ("await x.store(session)", []),
        ("await asyncio.gather(x.store(session))", []),
        ("await asyncio.create_task(x.store(session))", []),
        ("job = x.store(session); await job", []),
        ("await run(x, session)", []),
        ("await x.store(session); x.store(session)", ["CV022"]),
        ("x.store(session)", ["CV022"]),
        # Code that asks first knows plain methods as well.
        ("job = x.store(session); await job if inspect.isawaitable(job) else None", ["CV022"]),
        ("job = x.store(session); job = await job if inspect.isawaitable(job) else job", ["CV022"]),
        ("await job if inspect.isawaitable(job := x.store(session)) else None", ["CV022"]),
        ("job = run(x, session); await job if inspect.isawaitable(job) else None", ["CV022"]),
        ("await settle(x.store(session))", ["CV022"]),
        ("job = x.store(session); await job if hasattr(job, '__await__') else None", ["CV022"]),
        ("job = x.store(session); await job if hasattr(job, 'done') else None", []),
        ("job = x.store(session); one = made(); await job; await one if inspect.isawaitable(one) else None", []),
    ],
)
@pytest.mark.parametrize("where", GETS_ONE)
def test_a_method_that_only_its_name_leads_to(tmp_path: Path, where: str, use: str, expected: list[str]) -> None:
    """Code that awaits what it calls means a coroutine of another class, and not the plain method of that name."""
    route = ASYNC_ROUTE.replace("Session)", "AsyncSession, kept=Depends(made))")
    a = source_analysis(tmp_path, f"{BY_NAME}{route}{GETS_ONE[where].format(use)}\n")
    assert [code for code in codes(a) if code != "CV011"] == expected


@pytest.mark.parametrize("annotation", ["x: Thing", "x: 'Thing | None'"])
def test_a_method_of_a_class_that_is_known(tmp_path: Path, annotation: str) -> None:
    """The call runs no method of the name that another class has."""
    source = BY_NAME.replace("async def store", "def store").replace("await db.scalar(2)", "db.add(2)")
    a = source_analysis(
        tmp_path, f"{source}{ROUTE.replace('Session,', 'AsyncSession,')}{annotation} = made()\n    x.store(session)\n"
    )
    assert codes(a) == []


@pytest.mark.parametrize(
    ("sync", "source"),
    [
        ("Csv().store(Session(eng))", ""),
        ("with Session(eng) as db:\n        Csv().store(db)", ""),
        ("Csv().store(opened())\ndef opened():\n    return Session(eng)", " from `app.m.opened`"),
    ],
)
def test_a_method_that_sync_code_calls_and_whose_name_async_code_calls(tmp_path: Path, sync: str, source: str) -> None:
    """The entry says that it goes by the name: the async code may mean the method of another class."""
    route = ASYNC_ROUTE.replace("Session)", "AsyncSession, x=Depends(made))")
    a = source_analysis(tmp_path, f"{BY_NAME}{route}x.store(session)\ndef script():\n    {sync}\n")
    [entry] = [entry for entry in a.entries if entry.code == "CV022"]
    assert blocked(a) == [("db.scalar(1)", "CV022")]
    assert entry.message.endswith(
        f"code in sight gives it a sync one{source}, and async code gives one to a method of this name, maybe another"
    )
    assert entry.fix == (
        "if that may be this method, make both async, and write the type where one is given, as in `db: AsyncSession`, "
        "or keep the code of the sync one apart; if not, nothing is to do"
    )


EXPORTERS = (
    "class Csv:\n    def __init__(self, db):\n        self.db = db\n    def export(self):\n"
    "        rows = self.db.scalars(1)\n        return rows.all()\nclass Names(Csv):\n    def export(self):\n"
    "        self.db.execute(2)\nALL = {'csv': Csv, 'names': Names}\n"
)
MADE_ELSEWHERE = {
    "in its place": ("", "return ALL[kind]({}).export()"),
    "in a variable": ("", "cls = ALL[kind]\n    one = cls({})\n    return one.export()"),
    "with a default": ("", "return ALL.get(kind, Csv)({}).export()"),
    "by its name": ("", "return ALL[kind](db={}).export()"),
    "in a loop": ("", "return [cls({}).export() for cls in ALL.values()]"),
    "in a function without types": ("def run(kind, db):\n    return ALL[kind](db).export()\n", "return run(kind, {})"),
    "in a table that is filled": ("MORE = {}\nMORE['a'] = Csv\nMORE['b'] = Names\n", "return MORE[kind]({}).export()"),
    "one of two": ("", "cls = Csv if kind else Names\n    return cls({}).export()"),
}
TOOL_WITH_TABLE = (
    "class Tool:\n    kinds = {'a': Csv}\n    def __init__(self, db):\n        self.db = db\n"
    "    def go(self, kind):\n        return self.kinds[kind](self.db).export()\n"
)
TOOL_WITH_OBJECT = (
    "class Tool:\n    def __init__(self, db, kind):\n        self.one = ALL[kind](db)\n"
    "    def go(self):\n        return self.one.export()\n"
)
ONE_EXPORTER = (
    "class Csv:\n    def __init__(self, db):\n        self.db = db\n    def export(self):\n        {}\n"
    "ALL = {{'csv': Csv}}\n"
)
ONE = "ALL[kind](session).export()"
KIND_ROUTE = ROUTE.replace("session: Session", "kind, session: Session")


@pytest.mark.parametrize("where", MADE_ELSEWHERE)
def test_an_object_of_a_class_that_a_table_has(tmp_path: Path, where: str) -> None:
    """The call that makes it has one entry for all of these classes, whatever their methods do with the session."""
    more, use = MADE_ELSEWHERE[where]
    source = f"{EXPORTERS}{more}{KIND_ROUTE}"
    a = source_analysis(tmp_path / "a", f"{source}{use.format('session')}\n")
    [entry] = a.entries
    maker = "run" if more.startswith("def run") else "route"
    assert (entry.code, entry.severity) == ("CV022", "edit")
    assert entry.message == (
        f"`app.m.{maker}` makes an object of `app.m.Csv`, `app.m.Names` with an async session, and nothing in them "
        "shows that it is one"
    )
    assert (entry.fix or "").startswith("annotate the parameter of `__init__` that gets it")
    # Of a sync one there is nothing to say.
    b = source_analysis(tmp_path / "b", f"{source}session.flush()\n    {use.format('Session(eng)')}\n")
    assert b.blocked == ()


@pytest.mark.parametrize("where", MADE_ELSEWHERE)
def test_what_follows_for_an_object_of_a_class_that_a_table_has(tmp_path: Path, where: str) -> None:
    """Once the parameter is annotated, each method has its own entry, with the call that leads to it."""
    more, use = MADE_ELSEWHERE[where]
    source = f"{EXPORTERS}{more}{KIND_ROUTE}{use.format('session')}\n"
    root = copy_converted(source_analysis(tmp_path / "a", source), tmp_path / "b")
    path = root / "src/app/m.py"
    text = path.read_text().replace("__init__(self, db)", "__init__(self, db: AsyncSession)")
    path.write_text(f"from sqlalchemy.ext.asyncio import AsyncSession\n{text}")
    entries = convert_analysed(root)[0].entries
    assert [(entry.code, entry.severity, entry.message.split("`")[1]) for entry in entries] == [
        ("CV021", "edit", f"app.m.{name}.export") for name in ("Csv", "Names")
    ]
    line = next(line for line in path.read_text().splitlines() if ".export()" in line)
    number = path.read_text().splitlines().index(line) + 1
    assert all(f"in line {number}" in entry.message for entry in entries)


@pytest.mark.parametrize(
    ("before", "after", "use"),
    [
        # Its methods are coroutines, give one back, or do nothing with the session that has to be awaited.
        ("rows = self.db.scalars(1)", "rows = await self.db.scalars(1)", "await ALL[kind](session).export()"),
        (
            "rows = self.db.scalars(1)\n        return rows.all()",
            "return self.db.scalar(1)",
            "await ALL[kind](session).export()",
        ),
        ("rows = self.db.scalars(1)\n        return rows.all()", "self.db.add(1)", "ALL[kind](session).export()"),
        ("self, db", "self, db: AsyncSession", "ALL[kind](kind).export()"),
        (
            "rows = self.db.scalars(1)",
            "read = self.db.scalars\n        rows = await read(1)",
            "await ALL[kind](session).export()",
        ),
        # What is made of it may be no object, and get no session.
        ("self.db = db", "self.db = db", "ALL[kind]"),
        ("self.db = db", "self.db = db", "ALL[kind](kind).export()"),
    ],
)
def test_an_object_of_a_class_in_a_table_that_is_right(tmp_path: Path, before: str, after: str, use: str) -> None:
    """There is nothing to say of it."""
    source = EXPORTERS.partition("class Names")[0].replace(before, after)
    source = source.replace("def export", "async def export") if "await self" in after else source
    source = f"from sqlalchemy.ext.asyncio import AsyncSession\n{source}ALL = {{'csv': Csv}}\n"
    route = ASYNC_ROUTE.replace("session: Session", "kind, session: AsyncSession")
    a = source_analysis(tmp_path, f"{source}{route}return {use}\n")
    assert (codes(a), a.out_of_sight) == ([], {})


@pytest.mark.parametrize(
    ("source", "use"),
    [
        # What the class is given has the session, and what makes the object may be in another one.
        (EXPORTERS.replace("db.scalars", "db.session.scalars").replace("execute", "add"), "ALL[kind](ctx).export()"),
        (f"{EXPORTERS}{TOOL_WITH_TABLE}", "Tool(session).go(kind)"),
        (f"{EXPORTERS}{TOOL_WITH_OBJECT}", "Tool(session, kind).go()"),
        # What awaits something on it is another function, or the constructor.
        (f"def rows(db):\n    return db.scalars(1).all()\n{ONE_EXPORTER.format('return rows(self.db)')}", ONE),
        (ONE_EXPORTER.format("return self.n").replace("self.db = db", "self.n = db.scalars(1).all()"), ONE),
        # Its code names the method of the session, and calls it from there.
        (ONE_EXPORTER.format("read = self.db.scalars\n        return read(1).all()"), ONE),
        (ONE_EXPORTER.format("return self.read(1).all()").replace("self.db = db", "self.read = db.scalars"), ONE),
    ],
)
def test_what_an_object_of_a_class_in_a_table_is_given(tmp_path: Path, source: str, use: str) -> None:
    """The session is followed to where the call has it, and from there to what awaits something on it."""
    [entry] = source_analysis(tmp_path, f"{source}{KIND_ROUTE}return {use}\n").entries
    assert (entry.code, " makes an object of `app.m.Csv" in entry.message) == ("CV022", True)


def test_the_constructor_of_a_class_in_a_table(tmp_path: Path) -> None:
    """Once its parameter is annotated, the constructor has the entry, which is an edit: it gets an async session."""
    source = ONE_EXPORTER.format("return self.n").replace("self.db = db", "self.n = db.scalars(1).all()")
    source = source.replace("self, db", "self, db: Session")
    root = source_analysis(tmp_path, f"{source}{KIND_ROUTE}return {ONE}\n").facts.config.root
    [entry] = convert_analysed(root)[0].entries
    assert (entry.code, entry.severity) == ("CV021", "edit")
    assert "`app.m.Csv.__init__` stays sync" in entry.message


ANNOTATED = {
    "a constructor": "class Csv:\n    def __init__(self, db: Session):\n        self.db = db\n",
    "that of a base": "class Kept:\n    def __init__(self, db: Session):\n        self.db = db\nclass Csv(Kept):\n",
    "a field": "@dataclass\nclass Csv:\n    db: Session\n",
    "a context": "class Csv:\n    def __init__(self, ctx: Context):\n        self.db = ctx.session\n",
    "an object that it makes": (
        "class Kept:\n    def __init__(self, db):\n        self.db = db\n"
        "class Csv:\n    def __init__(self, db: Session):\n        self.kept = Kept(db)\n"
    ),
}
WITH_ROWS = "from dataclasses import dataclass\ndef rows(db):\n    return db.scalars(1).all()\n"


@pytest.mark.parametrize("where", ANNOTATED)
def test_a_class_in_a_table_that_says_what_it_gets(tmp_path: Path, where: str) -> None:
    """No type of it is missing: what gets the session from it has the entry, as when the class is called by name."""
    given = "ctx" if where == "a context" else "session"
    kept = "self.kept.db" if where == "an object that it makes" else "self.db"
    source = f"{WITH_ROWS}{ANNOTATED[where]}    def export(self):\n        return rows({kept})\nALL = {{'csv': Csv}}\n"
    a = source_analysis(tmp_path / "a", f"{source}{KIND_ROUTE}return ALL[kind]({given}).export()\n")
    b = source_analysis(tmp_path / "b", f"{source}{KIND_ROUTE}return Csv({given}).export()\n")
    assert blocked(a) == [("db.scalars(1)", "CV022")]
    assert [(entry.message, entry.fix) for entry in a.entries] == [(entry.message, entry.fix) for entry in b.entries]


@pytest.mark.parametrize(
    ("body", "reason"),
    [
        ("return rows(db)", "the object is a sync one from one of its sources, and an async one from another"),
        ("event.listen(db, 'after_commit', print)", "it gets an async object, which has no events"),
    ],
)
def test_a_class_in_a_table_that_says_what_it_gets_and_gets_both(tmp_path: Path, body: str, reason: str) -> None:
    """The entry is that of a direct call then too: an annotation as an async one would be wrong for the sync side."""
    source = f"{WITH_ROWS}def use(db):\n    {body}\n{ANNOTATED['a constructor']}"
    source = f"{source}    def export(self):\n        use(self.db)\nALL = {{'csv': Csv}}\n"
    source += f"def script(kind):\n    ALL[kind](Session(eng)).export()\n{KIND_ROUTE}ALL[kind](session).export()\n"
    [found] = source_analysis(tmp_path, source).blocked
    assert reason in found.reason


@pytest.mark.parametrize("more", ["", "Csv(session).export()\n    "])
def test_a_listener_on_what_an_object_of_a_class_in_a_table_has(tmp_path: Path, more: str) -> None:
    """It has one entry, also when the class is called by its name as well."""
    source = f"def hook(db):\n    event.listen(db, 'after_commit', print)\n{ANNOTATED['a constructor']}"
    source += f"    def export(self):\n        hook(self.db)\nALL = {{'csv': Csv}}\n{KIND_ROUTE}{more}"
    a = source_analysis(tmp_path, f"{source}ALL[kind](session).export()\n")
    entries = [entry for entry in convert_analysed(a.facts.config.root)[0].entries if entry.severity == "edit"]
    assert [entry.path.read_text().splitlines()[entry.line - 1].strip() for entry in entries] == [
        "event.listen(db, 'after_commit', print)"
    ]


def test_an_object_of_a_class_in_a_table_that_is_called(tmp_path: Path) -> None:
    """Its ``__call__`` has the entries that another method has: with the call, and then where the ``await`` is."""
    source = (
        ONE_EXPORTER.format("return self.db.scalar(1)").replace("export", "__call__").replace("db)", "db: Session)")
    )
    source += f"{KIND_ROUTE}return ALL[kind](session)()\n"
    root = copy_converted(source_analysis(tmp_path / "a", source), tmp_path / "b")
    [entry] = convert_analysed(root)[0].entries
    assert (entry.code, entry.severity) == ("CV021", "edit")
    assert "gives an async session to what may be this function" in entry.message
    path = root / "src/app/m.py"
    text = path.read_text().replace("def __call__", "async def __call__")
    path.write_text(text.replace("return self", "return await self"))
    [entry] = convert_analysed(root)[0].entries
    assert (entry.code, entry.message.split("`")[5]) == ("CV010", "app.m.Csv.__call__")


def test_an_object_of_a_class_in_a_table_that_sync_code_makes_too(tmp_path: Path) -> None:
    """No type is right for both."""
    script = "def script(kind):\n    return ALL[kind](Session(eng)).export()\n"
    a = source_analysis(tmp_path, f"{EXPORTERS}{script}{KIND_ROUTE}return ALL[kind](session).export()\n")
    [entry] = [entry for entry in a.entries if entry.code == "CV022"]
    assert entry.message.endswith("nothing in them shows that it is one; `app.m.script` makes one with a sync session")
    assert (entry.fix or "").startswith("make both async, and write the type where one is given, as in `db: AsyncSe")


def test_a_class_that_several_calls_find_in_a_table(tmp_path: Path) -> None:
    """A constructor is annotated once, so only the first call has the entry; the next one has that of another class."""
    more = "class More:\n    def __init__(self, db):\n        db.execute(3)\nMORE = {'csv': Csv, 'more': More}\n"
    use = f"{ONE}\n    MORE[kind](session)\n    ALL[kind](session)\n"
    a = source_analysis(tmp_path, f"{EXPORTERS}{more}{KIND_ROUTE}{use}")
    assert [(entry.code, re.findall("`app.m.(.*?)`", entry.message)) for entry in a.entries] == [
        ("CV022", ["route", "Csv", "Names"]),
        ("CV022", ["route", "More"]),
    ]


def test_an_object_of_a_class_that_is_made_in_both_ways(tmp_path: Path) -> None:
    """What the call by its name leads to has the entry, and the table none more."""
    source = f"{EXPORTERS.partition('class Names')[0]}ALL = {{'csv': Csv}}\n"
    a = source_analysis(
        tmp_path, f"{source}{KIND_ROUTE}Csv(session).export()\n    return ALL[kind](session).export()\n"
    )
    assert blocked(a) == [("self.db.scalars(1)", "CV022")]
    named = source.replace("self.db.scalars(1)", "self.db.scalars").replace("rows.all()", "rows(1).all()")
    a = source_analysis(
        tmp_path / "named", f"{named}{KIND_ROUTE}Csv(session).export()\n    return ALL[kind](session).export()\n"
    )
    assert blocked(a) == [("self.db.scalars", "CV022")]


@pytest.mark.parametrize("typed", ["db", "db: Session"])
@pytest.mark.parametrize("where", ["a table", "a registry", "a parameter", "a bus", "a loop", "a name in the module"])
def test_what_else_a_function_does_that_code_finds_elsewhere(tmp_path: Path, where: str, typed: str) -> None:
    """A listener on an async session raises, and the question for its class has another answer then."""
    source, use = FOUND_ELSEWHERE[where]
    route = f"{ROUTE}{use.format('session')}\n    session.commit()\n"
    source = source.replace("def store(db", f"def store({typed}")
    listening = source.replace("db.scalar(1)", "event.listen(db, 'after_flush', print)")
    a = source_analysis(tmp_path / "a", f"{listening}{route}")
    assert blocked(a) == [("event.listen(db, 'after_flush', print)", "CV030")]
    assert "getattr(db, 'sync_session', db)" in (a.blocked[0].fix or "")
    b = source_analysis(tmp_path / "b", f"{source.replace('db.scalar(1)', 'made(isinstance(db, Session))')}{route}")
    assert [text_at(b, site) for site in b.class_questions] == ["Session"]
    # Of a function that only sync code finds there is nothing to say.
    route = f"{ROUTE}session.commit()\ndef script():\n    {use.format('Session(eng)')}\n"
    c = source_analysis(tmp_path / "c", f"{listening}{route}def kind({typed}):\n    isinstance(db, Session)\n")
    assert (blocked(c), c.class_questions) == ([], {})


@pytest.mark.parametrize("given", ["session, 1", "1, session"])
def test_an_untyped_function_with_its_own_place_for_the_session(tmp_path: Path, given: str) -> None:
    """The object that a method is of, and what ``partial`` gives it, come before what the call has."""
    source = "def store(db, x):\n    db.scalar(1)\nALL = {'a': store}\n"
    a = source_analysis(tmp_path, f"{source}{ROUTE}ALL['a']({given})\n")
    assert blocked(a) == ([("db.scalar(1)", "CV022")] if given.startswith("session") else [])


@pytest.mark.parametrize("use", ["{}, 1", "partial({}, 1)", "{}, args=(1,)"])
def test_a_function_that_is_passed_on_with_something_else(tmp_path: Path, use: str) -> None:
    """Only the arguments that it is given count."""
    source = f"{LOOSE}{WITH_TASKS}pool.submit({use.format('loose')})\n    made(session)\n"
    assert source_analysis(tmp_path, source).blocked == ()


def test_a_function_that_is_passed_on_with_a_sync_session(tmp_path: Path) -> None:
    """It is on the sync side as one that is called with it, unless something gives it an async one as well."""
    source = f"{READ}{LOOSE}{WITH_TASKS}"
    a = source_analysis(tmp_path, f"{source}session.flush()\n    tasks.add_task(read, Session(eng))\n")
    assert (names(a), a.pinned, a.blocked) == ({"route"}, {"app.m.read": "app.m.route"}, ())
    a = source_analysis(tmp_path, f"{source}session.flush()\n    pool.submit(read, Session(eng))\n")
    assert (names(a), a.pinned, a.blocked) == ({"route"}, {"app.m.read": "app.m.route"}, ())
    a = source_analysis(tmp_path, f"{source}tasks.add_task(read, Session(eng))\n    tasks.add_task(read, session)\n")
    assert "app.m.read" in a.split_needed
    assert blocked(a) == [("session.scalar(1)", "CV020")]
    a = source_analysis(tmp_path, f"{COPY}{LOOSE}{WITH_TASKS}tasks.add_task(copy, Session(eng), session)\n")
    assert "from one call in `app.m.route`: `Session(eng)` is sync, and `session` is async" in a.entries[0].message


@pytest.mark.parametrize(
    ("annotation", "sites", "left"),
    [
        ("tuple[int, Session]", ["both[1].flush()"], []),
        ("tuple[Session, ...]", ["both[0].flush()", "both[1].flush()"], []),
        ("tuple[int, Session] | list[Session]", [], [("both[0].flush()", "CV022"), ("both[1].flush()", "CV022")]),
        ("Callable[[Session], int]", [], []),
        ("made[Session]", [], []),
    ],
)
def test_the_items_that_an_annotation_gives(
    tmp_path: Path, annotation: str, sites: list[str], left: list[tuple[str, str]]
) -> None:
    """Each item of a tuple has its own type, unless the annotation leaves that open."""
    body = "both[0].flush()\n    both[1].flush()"
    source = f"from typing import Callable\ndef use(both: {annotation}):\n    {body}\n{ROUTE}session.flush()\n"
    a = source_analysis(tmp_path, f"{source}    use(made())\n")
    assert awaited(a) == [*sites, "session.flush()", *(["use(made())"] if sites else [])]
    assert blocked(a) == left
    assert ("use" in retyped(a)) == bool(sites)


@pytest.mark.parametrize(
    ("alias", "annotation"),
    [
        ("Tree = list['Tree | int']", "Tree"),
        ("Tree = dict[str, 'Tree'] | list['Tree'] | str | None", "Tree"),
        ("type Tree = dict[str, Tree] | list[Tree] | str", "list[Tree]"),
        ("Tree = list['Other']\nOther = dict[str, 'Tree']", "Other"),
        ("Tree = list['Tree | Session']", "Tree"),
        ("Tree = tuple['Tree', Session]", "Tree"),
        ("Tree = dict[str, 'Tree | list[Session]']", "Tree"),
    ],
)
def test_an_annotation_that_is_made_of_itself(tmp_path: Path, alias: str, annotation: str) -> None:
    """It ends, whether or not a session is in it."""
    source = f"{alias}\ndef walk(tree: {annotation}) -> {annotation}:\n    for part in tree:\n        walk(part)\n"
    a = source_analysis(tmp_path, f"{source}    return tree\n{ROUTE}session.flush()\n    walk([session])\n")
    assert names(a) == {"route"}


# -- transactions and connections ------------------------------------------------------------------------------


@pytest.mark.parametrize(
    ("body", "sites"),
    [
        ("with session.begin_nested() as nested:\n        nested.rollback()", ["nested.rollback()"]),
        ("with session.begin() as tx:\n        tx.commit()", ["tx.commit()"]),
        ("tx = session.begin_nested()\n    tx.rollback()", ["session.begin_nested()", "tx.rollback()"]),
        ("with session.begin_nested() as nested:\n        nested.is_active", []),
        ("session.begin_nested()\n    session.rollback()", ["session.begin_nested()", "session.rollback()"]),
        ("session.flush()\n    return session.begin()", ["session.flush()"]),
        # One that is entered later is started there.
        ("tx = session.begin()\n    with tx:\n        tx.commit()", ["tx.commit()"]),
        (
            "with create_engine(1).begin() as c, c.begin_nested() as tx:\n        tx.close()\n        c.execute(1)",
            ["tx.close()", "c.execute(1)"],
        ),
    ],
)
def test_the_transactions_of_an_async_session(tmp_path: Path, body: str, sites: list[str]) -> None:
    """Their methods are coroutines, and one that is not entered begins when it is awaited; who gets one decides."""
    a = source_analysis(tmp_path, f"{ROUTE}{body}\n")
    assert (awaited(a), a.blocked) == (sites, ())


def test_the_transaction_that_a_session_has(tmp_path: Path) -> None:
    """What gives it is no coroutine, and what ends it is one."""
    body = "session.get_transaction().rollback()\n    t = session.get_nested_transaction()\n    t.commit()\n"
    body += "    session.connection().get_transaction().close()\n    session.in_transaction()\n"
    a = source_analysis(tmp_path, f"{ROUTE}{body}")
    ends = ["session.get_transaction().rollback()", "t.commit()", "session.connection().get_transaction().close()"]
    assert awaited(a) == [*ends[:2], ends[2].removesuffix(".get_transaction().close()"), ends[2]]
    assert (a.blocked, a.entries) == ((), ())


def test_a_method_that_an_async_transaction_lacks(tmp_path: Path) -> None:
    """The one of a session cannot be closed: a later rule reports the methods that are not known."""
    a = source_analysis(tmp_path, f"{ROUTE}tx = session.begin()\n    tx.close()\n")
    assert awaited(a) == ["session.begin()"]
    found = resolve_in(a.facts.symbols, "app.m.route", "tx.close()")
    assert isinstance(found, Resolved)
    assert (found.kind, found.owner) == ("session_unknown", "AsyncSessionTransaction")


@pytest.mark.parametrize(
    ("body", "place", "fix"),
    [
        (
            "with session.connection() as c:",
            "session.connection()",
            "`c = await session.connection()`, without a `with`",
        ),
        ("with session.connection():", "session.connection()", "`await session.connection()`, without a `with`"),
        ("conn = session.connection()\n    with conn as c:", "conn", "`c = conn`, without a `with`"),
        (
            "conn = session.connection()\n    with conn.execution_options(a=1) as c:",
            "conn.execution_options(a=1)",
            "`c = await conn.execution_options(a=1)`, without a `with`",
        ),
        (
            "with session.connection().execution_options(a=1) as c:",
            "session.connection().execution_options(a=1)",
            "`c = await (await session.connection()).execution_options(a=1)`, without a `with`",
        ),
    ],
)
def test_a_connection_that_is_started_already(tmp_path: Path, body: str, place: str, fix: str) -> None:
    """``async with`` cannot start it again, so the ``with`` is one finding, and its connection an async one."""
    use = "c.execute(1)" if " as c:" in body else "session.flush()"
    a = source_analysis(tmp_path, f"{ENGINES}{ROUTE}{body}\n        {use}\n")
    before = [] if place == "session.connection()" else ["session.connection()"]
    assert awaited(a) == [*before, use]
    assert a.enter_sites == {}
    assert blocked(a) == [(place, "CV022")]
    [entry] = a.entries
    assert "started already" in entry.message
    assert fix in (entry.fix or "")


def test_a_started_connection_that_is_awaited_already(tmp_path: Path) -> None:
    """``async with`` is no better around the ``await``."""
    source = "async def f(session: Session):\n    with (await session.connection()) as c:\n        await c.execute(1)\n"
    a = source_analysis(tmp_path, source)
    assert (a.await_sites, a.enter_sites) == ({}, {})
    assert "`c = await session.connection()`, without a `with`" in (a.entries[0].fix or "")
    for name in ("conn", "other"):
        used = f"conn = await session.connection()\n    other = made()\n    with {name} as c:"
        a = source_analysis(tmp_path, source.replace("with (await session.connection()) as c:", used))
        assert codes(a) == ["CV022"] * (name == "conn")


def test_a_connection_with_options_that_is_not_started(tmp_path: Path) -> None:
    """
    Those of the engine are set before there is a connection, and a sync engine stays as it is.

    A connection that gets them where it is opened is no finding: the engine can have them instead.
    """
    a = source_analysis(
        tmp_path,
        (
            f"{ENGINES}{ROUTE}with engine.execution_options(a=1).connect() as c:\n        c.execute(1)\n"
            "    with eng.connect().execution_options(a=1) as d:\n        d.execute(1)\n"
        ),
    )
    assert (awaited(a), a.blocked) == (["c.execute(1)"], ())
    a = source_analysis(
        tmp_path, f"{ENGINES}{ROUTE}with engine.connect().execution_options(a=1) as c:\n        c.execute(1)\n"
    )
    assert (awaited(a), a.blocked) == (["c.execute(1)"], ())


# -- what needs a sync engine ----------------------------------------------------------------------------------


@pytest.mark.parametrize(
    ("source", "left"),
    [
        ("async def f(e: Engine = Depends(new)):\n    Session(e)\n", ["Session(e)"]),
        ("async def f(e: AsyncEngine = Depends(new)):\n    Session(e)\n", ["Session(e)"]),
        ("async def f(e=Depends(new)):\n    sqlalchemy.MetaData().create_all(e)\n", ["MetaData().create_all(e)"]),
        (
            "async def f():\n    Session(engine)\n    sessionmaker(engine)\n",
            ["Session(engine)", "sessionmaker(engine)"],
        ),
        ("async def f():\n    e = create_async_engine('x')\n    Session(e)\n", ["Session(e)"]),
        (
            "async def f():\n    async with create_async_engine('x').begin() as c:\n        Session(c)\n",
            ["Session(c)"],
        ),
        ("mk = sessionmaker()\nmk.configure(bind=engine)\n", ["mk.configure(bind=engine)"]),
        ("mk = create_session_factory()\nmk.configure(bind=engine)\n", []),
        ("async def f():\n    return lambda: Session(bind=engine)\n", ["Session(bind=engine)"]),
        ("def f():\n    return list(Session(engine) for _ in 'ab')\n", ["Session(engine)"]),
        ("class K:\n    def __init__(self):\n        self.session = Session(engine)\n", ["Session(engine)"]),
    ],
)
def test_a_sync_object_made_in_code_that_is_async_already(tmp_path: Path, source: str, left: list[str]) -> None:
    """The engine is at fault that becomes async or that an earlier run made so, whatever is around the call."""
    a = source_analysis(tmp_path, f"{ENGINES}def new():\n    return engine\n{USED}{source}")
    assert [(text.removeprefix("sqlalchemy."), code) for text, code in blocked(a)] == [(text, "CV030") for text in left]
    assert all("it needs a sync engine" in item.reason for item in a.blocked)


@pytest.mark.parametrize(
    ("source", "calls", "expected"),
    [
        (
            "def opened(e: Engine) -> Session:\n    return create_session(e)\n",
            "opened(engine).flush()",
            {"opened": ("e", "return")},
        ),
        (
            "def opened(e: Engine):\n    e.dispose()\n    return create_session(bind=e)\n",
            "opened(engine).flush()",
            {"opened": ("e",)},
        ),
        (
            "def opened(e: Engine):\n    def new():\n        return create_session(e)\n    return new()\n",
            "opened(engine).flush()",
            {"opened": ("e",)},
        ),
        # What gives several, or one in a container, makes them as well.
        *(
            (f"def opened(e: Engine){returns}:\n    return {made}\n", f"{use}.flush()", {"opened": ("e", *names)})
            for returns, made, use, names in (
                (" -> list[Session]", "[create_session(e)]", "opened(engine)[0]", ["return"]),
                ("", "[create_session(e) for _ in 'ab']", "opened(engine)[0]", []),
                (" -> dict[str, Session]", "{'a': create_session(e)}", "opened(engine)['a']", ["return"]),
                (" -> 'tuple[Session]'", "(create_session(e),)", "opened(engine)[0]", ["return"]),
                ("", "[[create_session(e)]]", "opened(engine)[0][0]", []),
            )
        ),
        # Nothing here says that the engine is async, or a sync one is given too.
        ("def opened(e: Engine):\n    return e\n", "opened(engine)", {}),
        ("def opened(e: Engine):\n    e = made(e)\n    return create_session(e)\n", "opened(engine)", {}),
        ("def opened(e: Engine) -> Session:\n    return create_session(e)\n", "opened(eng).flush()", {}),
        ("def opened(e: Engine):\n    return Session(e)\n", "opened(eng).flush()", {}),
    ],
)
def test_an_engine_that_a_rewritten_factory_gets(
    tmp_path: Path, source: str, calls: str, expected: dict[str, tuple[str, ...]]
) -> None:
    """The callers give an async one by then, so its annotation changes and its methods are awaited."""
    a = source_analysis(tmp_path, f"{ENGINES}{source}{ROUTE}create_session(engine).flush()\n    {calls}\n")
    assert {name: found for name, found in retyped(a).items() if name != "route"} == expected
    assert ("e.dispose()" in awaited(a)) == ("dispose" in source)
    assert not any("dispose" in text for text, _ in blocked(a))


def test_an_engine_that_an_async_factory_gets_already(tmp_path: Path) -> None:
    """That says nothing of what becomes async, so what the function does with the engine is reported."""
    source = "from kwik.database import create_async_session\ndef opened(e: Engine):\n    e.dispose()\n"
    a = source_analysis(tmp_path, f"{ENGINES}{source}    return create_async_session(e)\n{USED}    opened(engine)\n")
    assert blocked(a) == [("e.dispose()", "CV022")]


# -- the attributes of classes ---------------------------------------------------------------------------------


@pytest.mark.parametrize(
    ("source", "expected"),
    [
        # A method that only the sync side uses says nothing of the session.
        (
            (
                "class Box(BaseModel):\n    session: Session\n    @property\n    def size(self):\n        return 1\n"
                "class Own(Hook):\n    def check(self, box: Box):\n        return box.size\n"
                f"{ROUTE}Box(session=session).session.flush()\n"
            ),
            {"app.m.Box": ("session",)},
        ),
        (
            (
                "class Box(BaseModel):\n    session: Session\n    old: Session\n"
                f"{ROUTE}Box(session=session, old=Session(eng)).session.flush()\n"
            ),
            {"app.m.Box": ("session",)},
        ),
        (
            (
                "class Box:\n    session: Session\nclass More(Box): ...\n"
                f"{ROUTE}Box(session=session).session.flush()\n    More(session=Session(eng))\n"
            ),
            {},
        ),
        (
            (
                "class Box:\n    session: Session\nclass Own(Hook):\n"
                "    def check(self, session: Session):\n        return Box(session=session)\n"
                f"{ROUTE}Box(session=session).session.flush()\n"
            ),
            {},
        ),
        (
            (
                "from dataclasses import dataclass\n@dataclass\nclass Box:\n"
                "    n: int\n    session: Session\n    old: Session\n"
                f"{ROUTE}Box(1, session, Session(eng)).session.flush()\n"
            ),
            {"app.m.Box": ("session",)},
        ),
        (
            (
                "from dataclasses import dataclass\n@dataclass(frozen=True)\nclass Box:\n"
                "    session: Session\n    old: Session\n"
                f"{ROUTE}Box(session, Session(eng)).session.flush()\n"
            ),
            {"app.m.Box": ("session",)},
        ),
        # With this option, the places are not those of the fields.
        (
            (
                "from dataclasses import dataclass\n@dataclass(kw_only=True)\nclass Box:\n"
                "    session: Session\n    old: Session\n"
                f"{ROUTE}Box(session, Session(eng))\n    session.flush()\n"
            ),
            {},
        ),
        # The constructor of such a class is not known, so either of them may get the sync one.
        (
            (
                "@made()\nclass Box:\n    old: Session\n    session: Session\n"
                f"{ROUTE}Box(session, Session(eng))\n    session.flush()\n"
            ),
            {},
        ),
        (
            f"@made()\nclass Box:\n    n: int\n    session: Session\n{ROUTE}Box(1, session)\n    session.flush()\n",
            {"app.m.Box": ("session",)},
        ),
        (
            (
                "class Box(BaseModel):\n    all: list[Session]\n    n: int\n"
                f"{ROUTE}for s in Box(all=[session], n=1).all:\n        s.flush()\n"
            ),
            {"app.m.Box": ("all",)},
        ),
    ],
)
def test_the_attributes_that_change(tmp_path: Path, source: str, expected: dict[str, tuple[str, ...]]) -> None:
    """Those that hold an async session in every object of the class."""
    a = source_analysis(tmp_path, source)
    assert a.retyped_attributes == expected
    assert a.blocked == ()


STARTED_ELSEWHERE = [
    # ``await`` or ``async with`` gets one of several, or gives it a name
    ("t = await session.begin()\n    await (t.commit() if session else t.rollback())", 0),
    ("await (session and session.commit())", 0),
    ("c = session.commit()\n    d = session.rollback()\n    await (c if session else d)", 0),
    ("c = session.scalar(1)\n    await (c or made())", 0),
    ("c = session.scalar(1)\n    await (session and c)", 0),
    ("c = session.scalar(1)\n    await (d := c)", 0),
    ("c = session.scalar(1)\n    await ((made() if session else c) or (d := made()))", 0),
    ("c = session.scalar(1)\n    await (made(1) if c else made())", 1),  # which is no value of it
    # nor is the left part of ``and``, which counts as true or is what 1.x awaited in vain
    ("c = session.scalar(1)\n    await (c and made(c))", 1),
    ("c = session.scalar(1)\n    d = session.scalar(2)\n    await (c and d and made())", 2),
    ("await (session.scalar(1) and made())", 1),
    ("await ((session.scalar(1) and session.commit()) or made())", 1),
    ("async with (t := session.begin()):\n        await t.rollback()", 0),
    ("async with (c := engine.connect()):\n        await c.scalar(1)", 0),
    # what the code of an async session keeps may be started in another place; what it drops cannot be
    ("t = session.begin()\n    await t.start()", 0),
    ("t = session.begin()\n    await made(t)", 0),
    ("own: AsyncSession = x\n    t = own.begin()\n    await made(t)", 0),
    ("session.begin_nested()", 1),
    # what this one gives cannot be awaited
    ("t = engine.begin()\n    async with t as c:\n        await c.scalar(1)", 0),
    ("t = engine.begin()\n    made(t)", 0),
]


@pytest.mark.parametrize(("body", "count"), STARTED_ELSEWHERE)
def test_a_transaction_that_is_started_elsewhere(tmp_path: Path, body: str, count: int) -> None:
    """Code of 2.0 gets no second ``await`` for what it awaits or enters in another way than at once."""
    header = "from sqlalchemy.ext.asyncio import AsyncEngine, AsyncSession\n"
    a = source_analysis(tmp_path, f"{header}async def f(session: AsyncSession, engine: AsyncEngine, x):\n    {body}\n")
    assert (len(a.await_sites), a.enter_sites, a.entries) == (count, {}, ())


@pytest.mark.parametrize("with_", ["with (t := session.begin()):", "with (t := session.begin()), lock:"])
def test_a_transaction_that_with_enters_and_names(tmp_path: Path, with_: str) -> None:
    """An ``await`` would give what no plain ``with`` enters: the transaction is left as it is."""
    a = source_analysis(tmp_path, f"{ROUTE}session.flush()\n    {with_}\n        t.rollback()\n")
    assert awaited(a) == ["session.flush()", "t.rollback()"]


def test_a_transaction_of_the_session_of_kwik(tmp_path: Path) -> None:
    """The dependency of kwik has the same name in both versions, and gives a sync session in 1.x."""
    body = "t = db.begin()\n    t.rollback()\n"
    header = "from kwik.dependencies import Session as Db\n"
    for word in ("", "async "):
        a = source_analysis(tmp_path, f"{header}@router.get('/')\n{word}def f(db: Db):\n    {body}")
        assert awaited(a) == ["db.begin()", "t.rollback()"]
