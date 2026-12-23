"""Tests for methods of kwik and of sessions that something else calls: a thread, an event loop, a table."""

from collections import Counter
from pathlib import Path

import pytest
from kwik_migrate.convert import findings

from .conftest import analyse_, write_files
from .snippets import Project, blocked, convert_files, text_at

HEADER = (
    "import asyncio\nimport anyio\nfrom functools import partial\nfrom fastapi import APIRouter\n"
    "from fastapi.concurrency import run_in_threadpool\nfrom kwik.crud import Context, crud_users\n"
    "from kwik.database import create_engine, create_session\nfrom sqlalchemy import Engine\n"
    "from sqlalchemy.ext.asyncio import AsyncSession\nfrom sqlalchemy.orm import Session\n"
    "from vendor import loop, made\nrouter = APIRouter()\nengine = create_engine(1)\n"
    "def used():\n    with engine.connect() as c:\n        c.scalar(1)\n"
    "@router.get('/used')\ndef uses():\n    used()\n"
)
"""A module whose engine becomes async."""
F = "@router.get('/')\nasync def f(session: Session, ctx: Context, qs):\n    "


def convert_function(tmp_path: Path, body: str, before: str = "") -> tuple[str, Project]:
    """Convert an ``async def`` route, and return its body with the project."""
    source = f"{HEADER}{before}{F}{body}\n"
    project = convert_files(tmp_path, {"pyproject.toml": "", "src/app/m.py": source})
    start = F.replace("session: Session", "session: AsyncSession")
    return project.files["src/app/m.py"].partition(start)[2].removesuffix("\n"), project


def records(tmp_path: Path, body: str, before: str = "") -> list[tuple[str, str | None, str, str | None]]:
    """Return what the analysis leaves in such a function: the code, that of its finding, why, and what to do."""
    write_files(tmp_path, {"src/app/m.py": f"{HEADER}{before}{F}{body}\n"})
    analysis = analyse_(tmp_path)
    return [
        (text, code, item.reason, item.fix)
        for (text, code), item in zip(blocked(analysis), analysis.blocked, strict=True)
    ]


# -- threads ---------------------------------------------------------------------------------------------------

LOAD = "def load(s: Session):\n    return s.scalar(1)\n"
CONN = "def conn_of(s: Session):\n    return s.connection()\n"
MAKE = "def make():\n    return create_session(engine)\n"
TYPED = [
    # what the thread gave is what the coroutine gives, with its type
    (
        "",
        "c = await asyncio.to_thread(session.connection)\n    c.execute(1)",
        "c = await session.connection()\n    await c.execute(1)",
    ),
    (
        "",
        "c = await run_in_threadpool(engine.connect)\n    await run_in_threadpool(c.execute, 1)\n    c.close()",
        "c = await engine.connect()\n    await c.execute(1)\n    await c.close()",
    ),
    (
        CONN,
        "c = await asyncio.to_thread(conn_of, session)\n    c.execute(1)",
        "c = await conn_of(session)\n    await c.execute(1)",
    ),
    # a factory of sessions stays in the thread, and gives an async one
    (
        MAKE,
        "s = await asyncio.to_thread(make)\n    s.flush()",
        "s = await asyncio.to_thread(make)\n    await s.flush()",
    ),
    # nothing else runs while one of these waits
    (
        "",
        "return await asyncio.wait_for(asyncio.to_thread(session.scalar, 1), 3)",
        "return await asyncio.wait_for(session.scalar(1), 3)",
    ),
    (
        "",
        "return await asyncio.shield(asyncio.to_thread(crud_users.get, entity_id=1, context=ctx))",
        "return await asyncio.shield(crud_users.get(entity_id=1, context=ctx))",
    ),
    (LOAD, "return await asyncio.to_thread(partial(load), session)", "return await load(session)"),
]


@pytest.mark.parametrize(("before", "body", "expected"), TYPED)
def test_a_thread_that_is_awaited_at_once(tmp_path: Path, before: str, body: str, expected: str) -> None:
    """The coroutine takes its place, and what it gives is used as what the coroutine gives."""
    found, project = convert_function(tmp_path, body, before)
    assert (found, project.entries) == (expected, [])


SESSION_CALL = "asyncio.to_thread(session.scalar, 1)"
LOADS = "asyncio.to_thread(load, session)"
AT_THE_SAME_TIME = [
    (f"job = {SESSION_CALL}\n    return await job", [SESSION_CALL]),
    (f"return await asyncio.gather({SESSION_CALL}, {LOADS})", [SESSION_CALL, LOADS]),
    ("return await asyncio.gather(*[asyncio.to_thread(session.scalar, q) for q in qs])", [SESSION_CALL[:-2] + "q)"]),
    (f"job = asyncio.create_task({SESSION_CALL})\n    return await job", [SESSION_CALL]),
    (f"return {SESSION_CALL}", [SESSION_CALL]),
    (
        "job = asyncio.to_thread(crud_users.get, entity_id=1, context=ctx)\n    return await job",
        ["asyncio.to_thread(crud_users.get, entity_id=1, context=ctx)"],
    ),
]


@pytest.mark.parametrize(("body", "calls"), AT_THE_SAME_TIME)
def test_threads_that_share_a_session(tmp_path: Path, body: str, calls: list[str]) -> None:
    """Coroutines in their place would use the session at the same time, so each stays and is a record."""
    found = records(tmp_path / "records", body, LOAD)
    assert [(text, code) for text, code, *_ in found] == [(call, "CV030") for call in calls]
    assert all("cannot run two statements at the same time" in reason for _, _, reason, _ in found)
    assert all("one call after the other" in (fix or "") for *_, fix in found)
    assert convert_function(tmp_path / "converted", body, LOAD)[0] == body


def test_threads_that_share_nothing(tmp_path: Path) -> None:
    """Each function has a session of its own, and all of them may run at the same time."""
    own = "def load():\n    with create_session(engine) as s:\n        return s.scalar(1)\n"
    body = "return await asyncio.gather(asyncio.to_thread(load), asyncio.to_thread(load))"
    found, project = convert_function(tmp_path, body, own)
    assert (found, project.entries) == ("return await asyncio.gather(load(), load())", [])


BULK = "call it on the sync one: `await session.run_sync(lambda sync: sync.bulk_save_objects(...))`"
LEFT = [
    ("await asyncio.to_thread(session.bulk_save_objects, [])", "CV025", BULK),
    ("t = await asyncio.to_thread(session.begin)", "CV032", "write `await session.begin()` in the place of the thread"),
    ("await loop.run_in_executor(None, session.begin_nested)", "CV032", "write `await session.begin_nested()`"),
    ("await loop.run_in_executor(None, session.commit)", "CV022", "await it in the event loop"),
]


@pytest.mark.parametrize(("body", "code", "fix"), LEFT)
def test_a_thread_that_no_coroutine_replaces(tmp_path: Path, body: str, code: str, fix: str) -> None:
    """The async session has no such method, or it does nothing in a thread: there is one entry."""
    found, project = convert_function(tmp_path, body)
    [entry] = project.entries
    assert (found, entry.code) == (body, code)
    assert (entry.fix or "").startswith(fix)


ORDERS = [
    ("await run_in_threadpool(partial(load, s=made(1)), made(2))", None),
    ("await run_in_threadpool(partial(load, x=made(1)), session, x=made(2))", None),
    ("await run_in_threadpool(partial(load, x=made(1)), session)", "await load(session, x=made(1))"),
    ("await run_in_threadpool(partial(load, made(1)), s=made(2))", "await load(made(1), s=made(2))"),
]


@pytest.mark.parametrize(("body", "expected"), ORDERS)
def test_the_order_of_the_arguments_in_a_thread(tmp_path: Path, body: str, expected: str | None) -> None:
    """Without ``partial``, the call evaluates its arguments as they were, or it stays and has an entry."""
    load = "def load(x, s: Session):\n    return s.scalar(x)\n"
    found, project = convert_function(tmp_path, body, load)
    assert found == (expected or body)
    assert project.codes == ([] if expected else ["CV022"])
    assert expected or "evaluated in another order" in project.entries[0].message


GETS = [
    ("s", "await run_in_threadpool(s.commit)", "`AsyncSession.commit`"),
    ("s", "await loop.run_in_executor(None, s.commit)", "`AsyncSession.commit`"),
    ("s: Engine", "await run_in_threadpool(s.connect)", "`AsyncEngine.connect`"),
]


@pytest.mark.parametrize(("parameter", "body", "method"), GETS)
def test_a_thread_that_gets_an_object_without_an_async_type(
    tmp_path: Path, parameter: str, body: str, method: str
) -> None:
    """Only the calls show that it is async, as for a method that is called without a thread."""
    given = "engine" if "Engine" in parameter else "session"
    _, project = convert_function(tmp_path, f"await go({given})", f"async def go({parameter}):\n    {body}\n")
    [entry] = project.entries
    assert entry.code == "CV022"
    assert f"`app.m.go` uses {method} without awaiting: async code gives it the object" in entry.message


LOG = "from sqlalchemy import event\nimport threading\ndef log(e):\n    event.listen(e, 'connect', made)\n"
STARTS_LOG = [
    ("threading.Thread(target=log, args=(engine,)).start()", True),
    ("threading.Thread(target=partial(log, engine)).start()", True),
    ("threading.Thread(target=lambda: log(engine)).start()", True),
    ("threading.Timer(3, log, kwargs={'e': engine}).start()", True),
    ("made.submit(log, engine)", True),
    # what these give is not read as closely
    ("threading.Thread(None, log, 'log', [engine]).start()", False),
    ("await asyncio.gather(asyncio.to_thread(log, engine))", False),
]


@pytest.mark.parametrize(("start", "is_certain"), STARTS_LOG)
def test_a_listener_in_what_a_thread_runs(tmp_path: Path, start: str, *, is_certain: bool) -> None:
    """It is on the sync engine inside the async one, as when the function is called; or it is reported."""
    write_files(tmp_path, {"src/app/m.py": f"{HEADER}{LOG}{F}{start}\n"})
    analysis = analyse_(tmp_path)
    assert [text_at(analysis, site) for site in analysis.listener_targets] == ["e"] * is_certain
    assert blocked(analysis) == [("event.listen(e, 'connect', made)", "CV030")] * (not is_certain)


WORKER = (
    "import threading\nfrom kwik.models import Base\n"
    "class Worker:\n    def __init__(self, e):\n        self.e = e\n    def run(self):\n        {}\n"
)
RUNS = ["threading.Thread(target={}).start()", "threading.Timer(3, {}).start()", "made.submit({})"]


@pytest.mark.parametrize(
    "start", [*RUNS, "loop.run_in_executor(None, {})", "threading.Thread(target=partial({})).start()"]
)
@pytest.mark.parametrize("worker", ["Worker(engine).run", "one.run"])
@pytest.mark.parametrize(
    ("body", "code", "said"),
    [
        ("self.e.dispose()", "CV030", "uses `AsyncEngine.dispose`"),
        ("with self.e.connect() as c:\n            c.execute(1)", "CV030", "uses `AsyncEngine.connect`"),
        ("Base.metadata.create_all(self.e)", "CV030", "uses `create_all`"),
        ("Session(self.e).scalar(1)", "CV024", "makes a sync session with `Session(self.e)`"),
    ],
)
def test_an_object_whose_method_a_thread_runs(  # noqa: PLR0913, PLR0917
    tmp_path: Path, body: str, code: str, said: str, worker: str, start: str
) -> None:
    """The thread gives the method nothing but its object, which has the engine that becomes async."""
    before = WORKER.format(body)
    _, project = convert_function(tmp_path, f"one = Worker(engine)\n    {start.format(worker)}", before)
    [entry, *_] = [entry for entry in project.entries if "`app.m.f`" not in entry.message]  # one for each place
    assert (entry.code, f"`app.m.Worker.run` {said}" in entry.message) == (code, True)


def test_a_function_that_a_thread_gives_to_another_one(tmp_path: Path) -> None:
    """The tuple with the arguments of a thread is no table: it is as with a pool, in both runs."""
    before = "import threading\ndef load(s: Session):\n    s.scalar(1)\ndef run(fn):\n    fn(create_session(engine))\n"
    found = []
    for number, start in enumerate(("made.submit(run, load)", "threading.Thread(target=run, args=(load,)).start()")):
        _, project = convert_function(tmp_path / f"first{number}", f"load(session)\n    {start}", before)
        again = convert_files(tmp_path / f"again{number}", {"pyproject.toml": ""} | project.files)
        found.append([(one.code, one.message, one.fix) for one in (*project.entries, *again.entries)])
    assert found[0] == found[1]
    assert {code for code, *_ in found[0]} & {"CV011", "CV022"} == set()
    assert found[0]


PLAIN_ENGINE = "sqlalchemy.create_engine('x')"
OWN_THREAD = (
    "import sqlalchemy\nimport threading\nfrom kwik.database import create_session_factory\n"
    "from sqlalchemy.orm import sessionmaker\nLocal = create_session_factory(engine)\n"
    "class Worker(threading.Thread):\n    def __init__(self, {}):\n        super().__init__()\n        self.it = it\n"
    "    def run(self):\n        with {} as one:\n            one.scalar(1)\n"
)
OF_OWN_THREADS = [
    ("it", "self.it.connect()", "engine", PLAIN_ENGINE),
    ("it: Engine", "self.it.begin()", "engine", PLAIN_ENGINE),
    ("it", "Session(self.it)", "engine", PLAIN_ENGINE),
    ("it", "create_session(self.it)", "engine", PLAIN_ENGINE),
    ("it: Engine", "create_session(self.it)", "engine", PLAIN_ENGINE),
    ("it", "self.it()", "Local", f"sessionmaker({PLAIN_ENGINE})"),
    ("it: sessionmaker", "self.it()", "Local", f"sessionmaker({PLAIN_ENGINE})"),
    ("it", "self.it", "session", f"Session({PLAIN_ENGINE})"),
]


@pytest.mark.parametrize(("parameter", "entered", "given", "plain"), OF_OWN_THREADS)
def test_a_thread_of_the_project_that_gets_what_becomes_async(
    tmp_path: Path, parameter: str, entered: str, given: str, plain: str
) -> None:
    """``start`` calls its ``run``, which has to be edited, in both runs; with something plain it is right."""
    before = OWN_THREAD.format(parameter, entered)
    for number, (one, expected) in enumerate(((given, {"edit": 1}), (plain, {}))):
        body = f"session.flush()\n    Worker({one}).start()"
        _, project = convert_function(tmp_path / f"first{number}", body, before)
        again = convert_files(tmp_path / f"again{number}", {"pyproject.toml": ""} | project.files)
        for entries in (project.entries, again.entries):
            found = [entry for entry in entries if entry.message.startswith("`app.m.Worker.run`")]
            edits = [entry for entry in found if entry.severity == "edit"]
            assert Counter(entry.severity for entry in edits) == expected
            assert {entry.code for entry in edits} <= {"CV031"}
            assert not any("call_sync" in (entry.fix or "") for entry in edits)  # it raises in a thread


RUNS_WITH = [
    # what it makes itself stays sync, and what nothing says anything of is no async session
    (f"with Session({PLAIN_ENGINE}) as s:\n        fn(s)", "", "CV021"),
    ("own = create_engine(1)\n    fn(create_session(own))", "", "CV021"),
    (f"def inner(do):\n        do(Session({PLAIN_ENGINE}))\n    inner(fn)", "", "CV021"),
    ("fn(made())", "", "CV021"),
    # the engine that others use becomes async, and the thread may be given the session
    ("fn(create_session(engine))", "", "CV030"),
    ("fn(*args)", ", session", "CV030"),
    ("fn(Session(args[0]))", ", engine", "CV030"),
]


@pytest.mark.parametrize("start", ["made.submit(run, load{})", "threading.Thread(target=run, args=(load{},)).start()"])
@pytest.mark.parametrize(("body", "more", "code"), RUNS_WITH)
def test_the_session_that_a_function_in_a_thread_gives_to_another_one(
    tmp_path: Path, body: str, more: str, code: str, start: str
) -> None:
    """The function has to be edited only when an async one gets there, in both runs."""
    before = f"import sqlalchemy\nimport threading\n{LOAD}def run(fn, *args):\n    {body}\n"
    _, project = convert_function(tmp_path / "first", f"session.flush()\n    {start.format(more)}", before)
    again = convert_files(tmp_path / "again", {"pyproject.toml": ""} | project.files)
    for entries in (project.entries, again.entries):
        assert [entry.code for entry in entries if entry.message.startswith("`app.m.load`")] == [code]


SAFELY = "def safely(fn, *args):\n    try:\n        fn(*args)\n    except ValueError:\n        made(fn)\n"
KEEPING = (
    "import sqlalchemy\nimport threading\nfrom fastapi import BackgroundTasks\n"
    "from kwik.database import create_session_factory\nfrom sqlalchemy.orm import sessionmaker\n"
    f"Local = create_session_factory(engine)\nPlain = sessionmaker({PLAIN_ENGINE})\n"
)
KEEPER = (
    "class Reports:\n    def __init__(self, it{}):\n        self.it = it\n"
    "    def build(self, code):\n        with {} as s:\n            s.scalar(code)\n"
)
OF_KEEPERS = [
    (": sessionmaker", "self.it()", "Local", "Plain"),
    (": sessionmaker[Session]", "self.it()", "Local", "Plain"),
    ("", "self.it()", "Local", "Plain"),
    (": Engine", "create_session(self.it)", "engine", PLAIN_ENGINE),
    ("", "create_session(self.it)", "engine", PLAIN_ENGINE),
    ("", "self.it", "session", "Plain()"),
]
THROUGH_WRAPPER = [
    ("made.submit(safely, {}, 1)", "CV030"),
    ("loop.run_in_executor(None, safely, {}, 1)", "CV030"),
    ("threading.Thread(target=safely, args=({}, 1)).start()", "CV030"),
    ("threading.Timer(3, safely, args=({}, 1)).start()", "CV030"),
    # nothing leads to it from here, and it has the same object
    ("safely({}, 1)", "CV022"),
    ("await asyncio.to_thread(safely, {}, 1)", "CV022"),
    ("await run_in_threadpool(safely, {}, 1)", "CV022"),
    ("made.submit(partial(safely, {}, 1))", "CV022"),
    ("BackgroundTasks().add_task(safely, {}, 1)", "CV022"),
]


@pytest.mark.parametrize(("start", "code"), THROUGH_WRAPPER)
@pytest.mark.parametrize(("parameter", "entered", "given", "plain"), OF_KEEPERS)
def test_a_method_that_a_wrapper_calls(  # noqa: PLR0913, PLR0917
    tmp_path: Path, parameter: str, entered: str, given: str, plain: str, start: str, code: str
) -> None:
    """Its object has what becomes async, whatever calls it: one edit in both runs, and none with something plain."""
    before = f"{KEEPING}{SAFELY}{KEEPER.format(parameter, entered)}"
    for number, (one, expected) in enumerate(((given, [code]), (plain, []))):
        body = f"session.flush()\n    reports = Reports({one})\n    {start.format('reports.build')}"
        _, project = convert_function(tmp_path / f"first{number}", body, before)
        again = convert_files(tmp_path / f"again{number}", {"pyproject.toml": ""} | project.files)
        for entries in (project.entries, again.entries):
            found = [entry for entry in entries if "`app.m.Reports.build`" in entry.message]
            assert [entry.code for entry in found if entry.severity == "edit"] == expected
            assert expected or all("needs no change" in (entry.fix or "") for entry in found)


THROUGH_HELPER = KEEPER.replace(
    "def build(self, code):", "def build(self, code):\n        self.write(code)\n    def write(self, code):"
)


@pytest.mark.parametrize(
    ("keeper", "method", "fix"),
    [
        (KEEPER, "build", findings.AWAIT_AS_VALUE.format("app.m.Reports.build")),
        (THROUGH_HELPER, "write", "await it in the event loop, or add the function that calls it to `async_roots`"),
    ],
)
def test_a_method_that_a_wrapper_calls_and_the_settings_name(
    tmp_path: Path, keeper: str, method: str, fix: str
) -> None:
    """That converts it, as its entry says, and leaves the wrapper to be edited."""
    before = f"{KEEPING}{SAFELY}{keeper.format(': sessionmaker', 'self.it()')}reports = Reports(Local)\n"
    source = {"src/app/m.py": f"{HEADER}{before}{F}safely(reports.build, 1)\n"}
    [entry] = convert_files(tmp_path / "first", {"pyproject.toml": ""} | source).entries
    assert entry.message.startswith(f"`app.m.Reports.{method}` uses")
    assert (entry.code, (entry.fix or "").startswith(fix)) == ("CV022", True)
    settings = {"pyproject.toml": '[tool.kwik-migrate]\nasync_roots = ["app.m.Reports.build"]\n'}
    second = convert_files(tmp_path / "second", settings | source)
    assert f"    async def {method}(self, code):\n        async with self.it() as s:\n" in second.files["src/app/m.py"]
    [left] = second.entries
    assert "`app.m.safely`, which gets it, calls it without awaiting it" in left.message


KEPT = "class Kept:\n    def __init__(self, it):\n        self.it = it\n    def run(self, fn):\n        fn(self.it)\n"
JOBS = (
    "class Jobs:\n    def __init__(self, make: sessionmaker[Session]):\n        self.make = make\n"
    "    def run(self, fn):\n        with self.make() as s:\n            fn(s)\n"
)
MAKES = "def run(fn, make: sessionmaker):\n    with make() as s:\n        fn(s)\n"
TAKES = "def give(do, s):\n    do(s)\ndef run(fn, make):\n    give(fn, make())\n"
BETWEEN = "def give(do, s):\n    do(s)\ndef run(fn):\n    own = {}\n    give(fn, create_session(own))\n"
GETS_FROM = [
    # the session is in what the thread gets
    (KEPT, "Kept(session).run, load", True),
    ("def run(fn, kept):\n    fn(kept['s'])\n", "run, load, {'s': session}", True),
    ("def run(fn, kept):\n    fn(kept[0])\n", "run, load, (session, 1)", True),
    (f"{KEPT}def run(fn, kept):\n    fn(kept.it)\n", "run, load, Kept(session)", True),
    # what makes it is, and only this thread says whether that is async
    (JOBS, "Jobs(Local).run, load", True),
    (JOBS, "Jobs(Plain).run, load", False),
    (MAKES, "run, load, Local", True),
    (MAKES, "run, load, Plain", False),
    (TAKES, "run, load, Local", True),
    (TAKES, "run, load, Plain", False),
    # a function in between makes the engine
    (BETWEEN.format("create_engine(1)"), "run, load", False),
    (BETWEEN.format("engine"), "run, load", True),
]


@pytest.mark.parametrize("load", [LOAD, LOAD.replace(": Session", "")])
@pytest.mark.parametrize(("wrapper", "given", "is_async"), GETS_FROM)
def test_a_wrapper_that_gives_what_the_thread_gives_it(
    tmp_path: Path, wrapper: str, given: str, load: str, *, is_async: bool
) -> None:
    """The function has an edit when it gets the async session, or a question without a type, and else no edit."""
    is_typed = ": Session" in load
    body, before = f"session.flush()\n    made.submit({given})", f"{KEEPING}{load}{wrapper}"
    _, project = convert_function(tmp_path / "first", body, before)
    again = convert_files(tmp_path / "again", {"pyproject.toml": ""} | project.files)
    expected = ("CV030" if is_typed else "CV010") if is_async else ("CV021" if is_typed else None)
    for entries in (project.entries, again.entries):
        assert {entry.code for entry in entries if "`app.m.load`" in entry.message} == {expected} - {None}


def test_a_thread_that_runs_a_coroutine_function(tmp_path: Path) -> None:
    """It gives back a coroutine that nothing awaits: an earlier run, or somebody after it, made the function one."""
    source = f"{HEADER}async def load(s: AsyncSession):\n    await s.commit()\n"
    source += "async def g(s: AsyncSession):\n    await asyncio.to_thread(load, s)\n"
    [entry] = convert_files(tmp_path, {"pyproject.toml": "", "src/app/m.py": source}).entries
    assert (entry.code, "which `asyncio.to_thread` gets" in entry.message) == ("CV010", True)
    source = source.replace(
        "await asyncio.to_thread(load, s)", "await asyncio.gather(asyncio.to_thread(load, s), made())"
    )
    [entry] = convert_files(tmp_path / "both", {"pyproject.toml": "", "src/app/m.py": source}).entries
    assert (entry.code, "cannot run two statements at the same time" in entry.message) == ("CV030", True)


def test_a_dispatcher_with_a_thread_for_the_others(tmp_path: Path) -> None:
    """What it gives to the thread is no coroutine function then, which only the code around it shows."""
    source = (
        f"{HEADER}class End:\n    async def refuse(self):\n        return 1\n    async def go(self, name):\n"
        "        handler = getattr(self, name, self.refuse)\n        if asyncio.iscoroutinefunction(handler):\n"
        "            return await handler()\n        return await run_in_threadpool(handler)\n"
    )
    assert "CV022" not in convert_files(tmp_path, {"pyproject.toml": "", "src/app/m.py": source}).codes


# -- event loops -----------------------------------------------------------------------------------------------

LOOPS = [
    ("return loop.run_until_complete(notify(1))", "return await notify(1)"),
    ("return asyncio.new_event_loop().run_until_complete(future=notify(1))", "return await notify(1)"),
    ("return asyncio.Runner(debug=True).run(notify(1))", "return await notify(1)"),
    ("return anyio.run(notify, 1, backend='asyncio')", "return await notify(1)"),
    ("return anyio.run(partial(notify, n=1))", "return await notify(n=1)"),
    ("return anyio.from_thread.run(notify, 1)", "return await notify(1)"),
    ("return anyio.run(crud_users.get, 1, ctx)", "return await crud_users.get(1, ctx)"),
    ("return async_to_sync(notify)(1) + 1", "return (await notify(1)) + 1"),
    ("return asyncio.run_coroutine_threadsafe(notify(1), loop).result()", "return await notify(1)"),
    ("job = notify(1)\n    return loop.run_until_complete(job)", "job = notify(1)\n    return await job"),
    # a function that is not a name, an attribute, a call or an item is called in parentheses
    ("return anyio.run(notify if qs else other, 1)", "return await (notify if qs else other)(1)"),
    ("return anyio.run((qs or notify), 1)", "return await (qs or notify)(1)"),
    ("return anyio.run(partial(qs or notify, 1))", "return await (qs or notify)(1)"),
    ("return anyio.run(lambda: notify(1))", "return await (lambda: notify(1))()"),
    ("return anyio.run({1: notify}[1], 1)", "return await {1: notify}[1](1)"),
    # a call that gives the function, or the coroutine, stays as a whole
    ("return anyio.run(partial(made(qs), 1))", "return await made(qs)(1)"),
    ("return async_to_sync(made(qs))(1)", "return await made(qs)(1)"),
    ("return async_to_sync(made())()", "return await made()()"),
    ("return asyncio.Runner().run(made(qs))", "return await made(qs)"),
    ("return asyncio.Runner().run(made())", "return await made()"),
    ("return async_to_sync(notify if qs else other)(1)", "return await (notify if qs else other)(1)"),
]
SYNC = "@router.get('/')\ndef f(session: Session, ctx: Context, qs):\n    session.flush()\n    "
ASYNC = "@router.get('/')\nasync def f(session: AsyncSession, ctx: Context, qs):\n    await session.flush()\n    "
NOTIFY = "async def notify(n):\n    return n\nasync def other(n):\n    return -n\n"
STARTS = f"from asgiref.sync import async_to_sync\n{NOTIFY}{SYNC}"


@pytest.mark.parametrize(("body", "expected"), LOOPS)
def test_an_event_loop_in_a_function_that_becomes_a_coroutine(tmp_path: Path, body: str, expected: str) -> None:
    """None can run where one runs already, so the coroutine is awaited in its place, as for ``asyncio.run``."""
    project = convert_files(tmp_path, {"pyproject.toml": "", "src/app/m.py": f"{HEADER}{STARTS}{body}\n"})
    assert project.files["src/app/m.py"].partition(ASYNC)[2] == f"{expected}\n"
    assert project.entries == []


LAMBDAS = [
    ("anyio.run(lambda: notify(1))", None),
    ("anyio.from_thread.run(partial(lambda n: notify(n) if qs else other(n), 1))", None),
    ("async_to_sync(lambda: crud_users.get(1, ctx))()", None),
    # what a lambda needs the result of, or gives to something else, stays a finding
    ("anyio.run(lambda: made(crud_users.get(1, ctx)))", "crud_users.get(1, ctx)"),
    ("anyio.run(lambda: [crud_users.get(n, ctx) for n in qs][0])", "crud_users.get(n, ctx)"),
    ("anyio.run(notify, made(lambda: other(1)))", "other(1)"),
]


@pytest.mark.parametrize(("body", "left"), LAMBDAS)
def test_a_lambda_that_an_event_loop_calls(tmp_path: Path, body: str, left: str | None) -> None:
    """The coroutine that it gives is awaited, as it was by the loop, so nothing in it has to change."""
    write_files(tmp_path, {"src/app/m.py": f"{HEADER}{STARTS}return {body}\n"})
    assert blocked(analyse_(tmp_path)) == ([] if left is None else [(left, "CV030")])


@pytest.mark.parametrize(
    ("body", "fix"),
    [
        ("with asyncio.Runner() as r:\n        return r.run(notify(1))", "leave the runner out"),
        ("return asyncio.run_coroutine_threadsafe(notify(1), loop).result(3)", "in the place of the call"),
        # a variable has what starts the loop, or what waits for it
        ("call = async_to_sync(notify)\n    return call(1)", "in the place of the call"),
        (
            "job = asyncio.run_coroutine_threadsafe(notify(1), loop)\n    return job.result()",
            "in the place of the call",
        ),
        ("return anyio.run(*qs)", "in the place of the call"),
        # only of ``partial`` it is known that the call gives a function with these arguments
        ("return anyio.run(made(qs))", "in the place of the call"),
        ("return anyio.run(made())", "in the place of the call"),
        ("return anyio.run(made(qs), 1)", "in the place of the call"),
        ("return anyio.from_thread.run(made())", "in the place of the call"),
        ("return anyio.run(partial(*qs))", "in the place of the call"),
    ],
)
def test_an_event_loop_that_stays(tmp_path: Path, body: str, fix: str) -> None:
    """Where more than the call has to change, or the call does not show the coroutine, there is one entry."""
    project = convert_files(tmp_path, {"pyproject.toml": "", "src/app/m.py": f"{HEADER}{STARTS}{body}\n"})
    assert project.files["src/app/m.py"].partition(ASYNC)[2] == f"{body}\n"
    [entry] = project.entries
    assert (entry.code, "it fails where an event loop runs already" in entry.message) == ("CV022", True)
    assert fix in (entry.fix or "")


def test_a_class_that_runs_coroutines_with_a_runner(tmp_path: Path) -> None:
    """It is there for sync code, and stays so, also when a test asks what it does in an event loop."""
    source = (
        f"{HEADER}async def notify(n):\n    return n\nclass Own:\n    def run(self, coro):\n"
        "        with asyncio.Runner() as runner:\n            return runner.run(coro)\n"
        "async def in_loop():\n    Own().run(notify(1))\n"
    )
    project = convert_files(tmp_path, {"pyproject.toml": "", "src/app/m.py": source})
    assert "    def run(self, coro):\n        with asyncio.Runner() as runner:" in project.files["src/app/m.py"]
    assert project.entries == []


def test_an_event_loop_in_a_variable_of_the_module(tmp_path: Path) -> None:
    """The function that calls it is in the event loop, and the module has nothing that fails."""
    source = f"{HEADER}{STARTS.replace(SYNC, '')}call = async_to_sync(notify)\n{SYNC}return call(1)\n"
    [entry] = convert_files(tmp_path, {"pyproject.toml": "", "src/app/m.py": source}).entries
    assert (entry.code, entry.message.partition(":")[0]) == ("CV022", "`app.m.f` calls `asgiref.sync.async_to_sync`")


def test_event_loops_of_code_that_stays_sync(tmp_path: Path) -> None:
    """A script starts one as before, and so does a method of the project that has such a name."""
    own = "class Own:\n    def run_until_complete(self, n):\n        return n\n"
    source = f"{HEADER}from asgiref.sync import async_to_sync\nasync def notify(n):\n    return n\n{own}"
    source += "def script():\n    loop.run_until_complete(notify(1))\n    anyio.run(notify, 1)\n"
    source += "def other():\n    call = async_to_sync(notify)\n    call(1)\n"
    kept = f"{source}{SYNC}return Own().run_until_complete(1)\n"
    project = convert_files(tmp_path, {"pyproject.toml": "", "src/app/m.py": kept})
    assert "    loop.run_until_complete(notify(1))\n    anyio.run(notify, 1)\n" in project.files["src/app/m.py"]
    assert project.files["src/app/m.py"].endswith("return Own().run_until_complete(1)\n")
    assert project.entries == []


GO = "async def notify(n):\n    return n\ndef go():\n    return asyncio.run(notify(1))\n"
KEEP = "KEPT = {}\ndef keep(fn):\n    KEPT[fn.__name__] = fn\n    return fn\n"
BUS = (
    "class Bus:\n    def __init__(self):\n        self.fns = {}\n    def on(self, name, fn):\n"
    "        self.fns.setdefault(name, []).append(fn)\n    def emit(self, name):\n"
    "        for fn in self.fns.get(name, []):\n            fn()\nbus = Bus()\nbus.on('a', go)\n"
)
ELSEWHERE = [
    (f"{GO}KEPT = {{'a': go}}\n", "return KEPT[qs]()", "f"),
    (f"{GO}KEPT = [go]\n", "return sum(fn() for fn in KEPT)", "f"),
    (f"{GO}def call(fn, s: Session):\n    s.flush()\n    return fn()\n", "return call(go, session)", "call"),
    (f"{GO}def deeper():\n    return go()\nKEPT = {{'a': deeper}}\n", "return KEPT[qs]()", "f"),
    (f"{KEEP}{GO.replace('def go', '@keep{0}def go')}".replace("{0}", "\n"), "return KEPT[qs]()", "f"),
    (f"{GO}{BUS}", "bus.emit('a')", "Bus.emit"),
]


@pytest.mark.parametrize(("before", "body", "caller"), ELSEWHERE)
def test_an_event_loop_of_a_function_that_no_call_names(tmp_path: Path, before: str, body: str, caller: str) -> None:
    """One runs already where it is called, and the settings convert it, after which only that call is left."""
    source = {"src/app/m.py": f"{HEADER}{before}{SYNC}{body}\n"}
    first = convert_files(tmp_path / "first", {"pyproject.toml": ""} | source)
    [entry] = first.entries
    assert entry.code == "CV022"
    assert entry.message.startswith(f"`app.m.go` calls `asyncio.run`: `app.m.{caller}` calls this function, or one")
    assert (entry.fix or "").startswith("add `app.m.go` to `async_roots`")
    [again] = convert_files(tmp_path / "again", {"pyproject.toml": ""} | first.files).entries
    assert again.message.partition(", in line")[0] == entry.message.partition(", in line")[0]
    assert (again.code, again.fix) == (entry.code, entry.fix)
    settings = {"pyproject.toml": '[tool.kwik-migrate]\nasync_roots = ["app.m.go"]\n'}
    second = convert_files(tmp_path / "second", settings | source)
    assert "async def go():\n    return await notify(1)\n" in second.files["src/app/m.py"]
    [left] = second.entries
    [again] = convert_files(tmp_path / "third", settings | second.files).entries
    assert left.code == again.code == "CV022"


@pytest.mark.parametrize(
    ("before", "body"),
    [
        (GO, "return globals()[f'g{qs}']()"),
        (f"{GO}def every(*steps):\n    return [step() for step in steps]\n", "return every(go)"),
    ],
)
def test_an_event_loop_of_a_function_that_comes_by_name_or_with_a_star(tmp_path: Path, before: str, body: str) -> None:
    """It is one that async code finds elsewhere, too, and the settings convert it."""
    source = {"src/app/m.py": f"{HEADER}{before}{SYNC}{body}\n"}
    [entry] = convert_files(tmp_path / "first", {"pyproject.toml": ""} | source).entries
    assert (entry.code, (entry.fix or "").startswith("add `app.m.go` to `async_roots`")) == ("CV022", True)
    settings = {"pyproject.toml": '[tool.kwik-migrate]\nasync_roots = ["app.m.go"]\n'}
    second = convert_files(tmp_path / "second", settings | source)
    assert "async def go():\n    return await notify(1)\n" in second.files["src/app/m.py"]
    [left] = second.entries
    assert "`app.m.go` becomes a coroutine" in left.message


@pytest.mark.parametrize("missing", ["return asyncio.run(notify(1))", "running = None"])
def test_an_event_loop_for_where_none_runs(tmp_path: Path, missing: str) -> None:
    """A function that tries to get the one that runs, and starts its own when there is none, is right everywhere."""
    before = (
        "async def notify(n):\n    return n\ndef go():\n    try:\n        running = asyncio.get_running_loop()\n"
        f"    except RuntimeError:\n        {missing}\n    if running is None:\n        return asyncio.run(notify(1))\n"
        "    return running.create_task(notify(1))\nKEPT = {'a': go}\n"
    )
    source = {"pyproject.toml": "", "src/app/m.py": f"{HEADER}{before}{SYNC}return KEPT[qs]()\n"}
    assert convert_files(tmp_path, source).entries == []


STARTED = "asyncio.run(notify(1))\n"


@pytest.mark.parametrize(
    ("then", "codes"),
    [
        (f"    else:\n        return running.create_task(notify(1))\n    return {STARTED}", []),
        (f"    if running is not None:\n        raise ValueError(running)\n    return {STARTED}", []),
        (f"    return running.create_task(notify(1)) if running else {STARTED}", []),
        (f"    print(running)\n    return {STARTED}", ["CV022"]),
        (f"    print(1 if running else 2)\n    return {STARTED}", ["CV022"]),
    ],
)
def test_an_event_loop_that_starts_whether_one_runs_or_not(tmp_path: Path, then: str, codes: list[str]) -> None:
    """A function that only catches the error starts its own where one runs, unless it has ended by then."""
    before = (
        "async def notify(n):\n    return n\ndef go():\n    try:\n        running = asyncio.get_running_loop()\n"
        f"    except RuntimeError:\n        running = None\n{then}KEPT = {{'a': go}}\n"
    )
    source = {"pyproject.toml": "", "src/app/m.py": f"{HEADER}{before}{SYNC}return KEPT[qs]()\n"}
    assert convert_files(tmp_path, source).codes == codes


@pytest.mark.parametrize(
    ("start", "is_right"),
    [
        ("threading.Thread(target=lambda: asyncio.run(fn(*args))).start()", True),
        ("threading.Timer(1, lambda: asyncio.run(fn(*args))).start()", True),
        ("made.submit(lambda: made(lambda: asyncio.run(fn(*args))))", True),
        ("made(lambda: asyncio.run(fn(*args)))", False),
    ],
)
def test_an_event_loop_in_a_lambda(tmp_path: Path, start: str, *, is_right: bool) -> None:
    """In a thread of its own, it is right whatever it runs."""
    before = f"import threading\nasync def notify(n):\n    return n\ndef go(fn, *args):\n    {start}\n"
    source = {"pyproject.toml": "", "src/app/m.py": f"{HEADER}{before}{SYNC}return go(notify, 1)\n"}
    project = convert_files(tmp_path, source)
    assert before in project.files["src/app/m.py"]
    assert [entry.code for entry in project.entries if entry.severity == "edit"] == ([] if is_right else ["CV030"])


@pytest.mark.parametrize(
    "body",
    [
        "return await asyncio.to_thread(KEPT[qs])",
        "return await asyncio.to_thread(lambda: KEPT[qs]())",
        "def work():\n        return KEPT[qs]()\n    return await asyncio.to_thread(work)",
        "return await loop.run_in_executor(None, KEPT[qs])",
    ],
)
def test_an_event_loop_that_a_thread_starts(tmp_path: Path, body: str) -> None:
    """It has the thread to itself, and so do a script and a route that stays ``def``."""
    source = f"{HEADER}{GO}KEPT = {{'a': go}}\n@router.get('/a')\ndef plain():\n    return KEPT['a']()\n{F}{body}\n"
    source += "if __name__ == '__main__':\n    KEPT['a']()\n"
    assert convert_files(tmp_path, {"pyproject.toml": "", "src/app/m.py": source}).entries == []


@pytest.mark.parametrize(
    ("before", "body"),
    [
        # the settings have no name for it
        (GO.partition("def go")[0], "def go():\n        return asyncio.run(notify(1))\n    return call(go, session)"),
        # and here they would not help
        (GO.replace("asyncio.run(notify(1))", "anyio.run(made())"), "return call(go, session)"),
    ],
)
def test_an_event_loop_that_the_settings_do_not_take_out(tmp_path: Path, before: str, body: str) -> None:
    """The function has to be written by hand."""
    before += "def call(fn, s: Session):\n    s.flush()\n    return fn()\n"
    [entry] = convert_files(tmp_path, {"pyproject.toml": "", "src/app/m.py": f"{HEADER}{before}{SYNC}{body}\n"}).entries
    assert entry.code == "CV022"
    assert "an `async def` function, await the coroutine in the place of the call, and await" in (entry.fix or "")


def test_a_module_of_async_roots_with_an_event_loop(tmp_path: Path) -> None:
    """Only a function that the setting names itself is called in the event loop for certain: this one is a script."""
    source = f"{HEADER.partition('def used')[0]}{GO}if __name__ == '__main__':\n    go()\n"
    result = convert_files(tmp_path, {"src/app/m.py": source})
    assert (result.files["src/app/m.py"], result.entries) == (source, [])


# -- methods that are named and not called ---------------------------------------------------------------------

GET = "`kwik.crud.autocrud.AutoCRUD.get` becomes a coroutine, and in "
VALUES = [
    ("g = partial(crud_users.get, context=ctx)\n    return g(entity_id=1)", "CV022", f"{GET}`app.m.f` it is kept"),
    (
        "t = {'a': crud_users.get}\n    return t['a'](entity_id=1, context=ctx)",
        "CV022",
        f"{GET}`app.m.f` a table has it",
    ),
    ("made(crud_users.get)", "CV011", f"{GET}`app.m.f` it is named here and not called"),
    ("made([session.scalar])", "CV022", "`AsyncSession.scalar` becomes a coroutine, and in `app.m.f` a table has it"),
    ("return call(session.commit)", "CV022", "`app.m.call`, which gets it, calls it without awaiting it"),
    ("add, flush = session.add, session.flush\n    flush()", "CV022", "`AsyncSession.flush` becomes a coroutine"),
    ("get = session.scalar\n    return list(map(get, qs))", "CV022", "`AsyncSession.scalar` becomes a coroutine"),
    ("made.end = session.commit\n    made.end()", "CV011", "`AsyncSession.commit` becomes a coroutine"),
    # only a task group, whose ``start`` is awaited, is known to await what it gets
    ("made.start(session.commit)", "CV011", "`AsyncSession.commit` becomes a coroutine"),
]
CALLS = "def call(fn):\n    return fn()\nasync def wait(fn):\n    return await fn()\n"


@pytest.mark.parametrize(("body", "code", "message"), VALUES)
def test_a_method_that_is_given_as_a_value(tmp_path: Path, body: str, code: str, message: str) -> None:
    """It is a coroutine function in 2.0, like a function of the project that becomes one, also in the next run."""
    found, project = convert_function(tmp_path / "first", body, CALLS)
    assert found == body
    for entries in (project.entries, convert_files(tmp_path / "second", project.files).entries):
        assert [entry.code for entry in entries] == [code]
        assert message in entries[0].message


def test_a_method_that_is_a_callback(tmp_path: Path) -> None:
    """What is known to call it does not await it, which is a record for a later report."""
    for number, body in enumerate(("return list(map(session.scalar, qs))", "return sorted(qs, key=session.scalar)")):
        [(text, code, reason, _)] = records(tmp_path / str(number), body)
        assert (text, code, reason) == ("session.scalar", "CV030", "callback that is called without being awaited")


@pytest.mark.parametrize(
    "body",
    [
        "g = partial(crud_users.get, context=ctx)\n    return await g(entity_id=1)",
        "t = {'a': crud_users.get}\n    return await t['a'](entity_id=1, context=ctx)",
        "return await wait(session.commit)",
        "made.add_task(session.commit)",
        "from kwik.api.endpoints.users import read_user_me\n    router.add_api_route('/me', read_user_me)",
        "made.setitem(made.overrides, crud_users.get, 1)",
        "made.overrides.pop(crud_users.get, None)",
        "return callable(session.commit)",
        "jobs = [q(1) for q in (session.scalar, session.scalars)]\n    return await asyncio.gather(*jobs)",
        "made(session.add)",
    ],
)
def test_a_method_that_is_given_to_what_awaits_it(tmp_path: Path, body: str) -> None:
    """Right code of 2.0 comes back as it is."""
    source = f"{HEADER}{CALLS}{F}{body}\n".replace("session: Session", "session: AsyncSession")
    source = source.replace("create_engine", "create_async_engine").partition("def used")[0]
    source += f"{CALLS}{F}{body}\n".replace("session: Session", "session: AsyncSession")
    project = convert_files(tmp_path, {"pyproject.toml": "", "src/app/m.py": source})
    assert (project.files["src/app/m.py"], project.entries) == (source, [])


DISPATCHER = (
    "class Dispatcher:\n    def __init__(self):\n        self.all = {{}}\n"
    "    def {}(self, name, function):\n        self.all[name] = function\n"
    "    {}def run(self, name, **given):\n        return {}self.all[name](**given)\ndispatcher = Dispatcher()\n"
)


@pytest.mark.parametrize("name", ["add_route", "add_api_route", "add_task", "add_event_handler", "start_soon"])
def test_a_method_that_an_own_object_gets(tmp_path: Path, name: str) -> None:
    """What the class does with it counts, and not that a router has a method of that name."""
    for number, (start, wait, codes) in enumerate((("", "", ["CV022"]), ("async ", "await ", []))):
        body = f"dispatcher.{name}('a', crud_users.get)\n    return await dispatcher.run('a', entity_id=1, context=ctx)"
        source = f"{HEADER}{DISPATCHER.format(name, start, wait)}{F}{body if wait else body.replace('await ', '')}\n"
        project = convert_files(tmp_path / f"first{number}", {"pyproject.toml": "", "src/app/m.py": source})
        for entries in (project.entries, convert_files(tmp_path / f"again{number}", project.files).entries):
            assert [entry.code for entry in entries] == codes
            assert all("`app.m.Dispatcher.run` calls it from there" in entry.message for entry in entries)


OWN = "class Own:\n    def __init__(self, {}):\n        self.get = partial(s.scalar, 1)\n        self.end = s.commit\n"
OF_UNKNOWN = [
    (
        "get = partial(s.scalar, 1)\n    return get()",
        "CV022",
        "in `app.m.go` it is kept: `app.m.go` calls it from there",
    ),
    ("{'c': s.commit}['c']()", "CV022", "in `app.m.go` a table has it: `app.m.go` calls what is in it"),
    ("return call(partial(s.scalar, 1))", "CV022", "`app.m.call`, which gets it, calls it without awaiting it"),
    ("return list(map(s.scalar, 'ab'))", "CV030", "to what calls it without awaiting it"),
    ("return partial(s.scalar, 1)", "CV011", "in `app.m.go` it is named here and not called"),
    ("return Own(s).get()", "CV022", "in `app.m.Own.__init__` it is kept: `app.m.go` calls it from there"),
]


@pytest.mark.parametrize("parameter", ["s", "s: Session"])
@pytest.mark.parametrize(("body", "code", "message"), OF_UNKNOWN)
def test_a_method_of_an_object_that_only_the_calls_show(
    tmp_path: Path, parameter: str, body: str, code: str, message: str
) -> None:
    """It has the entry that it has with a type, also in the next run."""
    before = f"{CALLS}{OWN.format(parameter)}def go({parameter}):\n    {body}\n"
    _, project = convert_function(tmp_path / "first", "return go(session)", before)
    for entries in (
        project.entries,
        convert_files(tmp_path / "second", {"pyproject.toml": ""} | project.files).entries,
    ):
        assert [entry.code for entry in entries if "`app.m.go`" in entry.message] == [code]
        assert any(message in entry.message for entry in entries)


@pytest.mark.parametrize("parameter", ["s", "s: AsyncSession"])
@pytest.mark.parametrize(
    "body",
    [
        "get = partial(s.scalar, 1)\n    return await get()",
        "end = s.commit if s else s.rollback\n    await end()",
        "await {'c': s.commit}['c']()",
        "return await wait(s.commit)",
        "own = Own(s)\n    await own.end()\n    return await own.get()",
        "return callable(s.commit) and s.commit is not made and {s.commit: 1}",
        "made.add_task(s.commit)",
        "get = {'a': 1}.get\n    return get('a')",
    ],
)
def test_a_method_of_an_object_that_only_the_calls_show_and_that_is_awaited(
    tmp_path: Path, parameter: str, body: str
) -> None:
    """Right code of 2.0 has no entry, with a type or without one."""
    header = HEADER.replace("create_engine", "create_async_engine").partition("def used")[0]
    before = f"{header}{CALLS}{OWN.format(parameter)}async def go({parameter}):\n    {body}\n"
    source = f"{before}@router.get('/')\nasync def f(session: AsyncSession):\n    return await go(session)\n"
    project = convert_files(tmp_path, {"pyproject.toml": "", "src/app/m.py": source})
    assert (project.files["src/app/m.py"], project.entries) == (source, [])


def test_a_method_in_a_variable_of_an_object_that_only_the_calls_show(tmp_path: Path) -> None:
    """With a type the call gets an ``await``, and here it has an entry."""
    [(text, code, _, fix)] = records(tmp_path, "go(session)", "def go(s):\n    end = s.commit\n    end()\n")
    assert (text, code) == ("s.commit", "CV022")
    assert "await what is called from there" in (fix or "")


def test_a_method_that_no_call_shows_to_be_of_a_session(tmp_path: Path) -> None:
    """Of a helper that nothing calls, and of one that gets something else, nothing is said."""
    before = "def go(s):\n    end = s.commit\n    end()\ndef other(s):\n    return partial(s.scalar, 1)\n"
    assert records(tmp_path, "go(made)", before) == []


@pytest.mark.parametrize(
    "body", ["threading.Thread(target=s.commit).start()", "made(map(s.scalar, 'ab'))", "do = [s.commit]\n    do[0]()"]
)
def test_a_function_that_only_names_a_method_and_that_both_sides_run(tmp_path: Path, body: str) -> None:
    """It gets a session of either kind, so it has to be split, as when it calls the method."""
    source = f"import threading\n{HEADER}def both(s: Session):\n    {body}\n"
    source += "@router.get('/')\ndef f(s: Session):\n    both(s)\n"
    files = {"pyproject.toml": '[tool.kwik-migrate]\nkeep_sync = ["app.kept"]\n', "src/app/m.py": source}
    files["src/app/kept.py"] = (
        "from sqlalchemy import create_engine\nfrom sqlalchemy.orm import Session\nfrom app.m import both\n"
        "def main():\n    both(Session(create_engine('x')))\n"
    )
    [entry] = convert_files(tmp_path, files).entries
    assert (entry.code, entry.message.partition(" is reached")[0]) == ("CV020", "`app.m.both`")
