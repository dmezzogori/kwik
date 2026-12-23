"""Tests for the coroutines that are not awaited where they are made: converted code does what it did before."""

import ast
import asyncio
import gc
import inspect
import time
import warnings
from pathlib import Path
from types import SimpleNamespace

import pytest
from kwik_migrate.convert.analysis import Analysis, analyse
from kwik_migrate.convert.config import Config

from .conftest import analyse_, check_invariants, project, roots_of
from .snippets import (
    HEADER,
    KWIK,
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

START = """
LOG, TASKS = [], []
async def notify(n):
    await asyncio.sleep(0)
    LOG.append(n)
    return n
def work():
    return 7
class Job:
    coro = None
    def close(self):
        return 5
"""
"""What code that is not converted yet has: ``notify`` is a coroutine before any conversion."""
SCHEDULE = "def schedule(coro):\n    TASKS.append(asyncio.create_task(coro))\n"


class Session:
    """A sync session, which notes what is done with it."""

    def __init__(self, log: list[object]) -> None:
        """Write to ``log``."""
        self.log = log

    def flush(self) -> None:
        """Note it."""
        self.log.append("flush")

    def commit(self) -> None:
        """Note it."""
        self.log.append("commit")

    def scalar(self, value: object) -> object:
        """Return the value."""
        return value


class AsyncSession(Session):
    """An async one."""

    async def flush(self) -> None:  # type: ignore[override]
        """Note it."""
        super().flush()

    async def commit(self) -> None:  # type: ignore[override]
        """Note it."""
        super().commit()

    async def scalar(self, value: object) -> object:  # type: ignore[override]
        """Return the value."""
        return super().scalar(value)


def _given_back(function: object) -> object:
    return function


def outcome(code: str, function: str, session: type[Session]) -> tuple[object, list[object]]:
    """Run a function of a module in an event loop, and return what it gives and what has been done by the end."""
    tree = ast.parse(code)
    tree.body = [line for line in tree.body if not isinstance(line, ast.Import | ast.ImportFrom)]
    names_: dict[str, object] = {
        "asyncio": asyncio,
        "inspect": inspect,
        "sqlalchemy": SimpleNamespace(create_engine=str),
        "APIRouter": lambda: SimpleNamespace(get=lambda _: _given_back),
        "Session": Session,
        "AsyncSession": AsyncSession,
        "Context": object,
        # What nothing in sight says anything of: it starts a coroutine, as many libraries do.
        "made": lambda coro=None: names_["TASKS"].append(asyncio.ensure_future(coro)) if coro else SimpleNamespace(),  # type: ignore[attr-defined]
    }
    exec(compile(tree, "m.py", "exec"), names_)  # noqa: S102
    log, tasks = names_["LOG"], names_["TASKS"]
    assert isinstance(log, list)
    assert isinstance(tasks, list)

    async def main() -> object:
        result = names_[function](session(log))  # type: ignore[operator]
        result = await result if inspect.iscoroutine(result) else result
        await asyncio.gather(*tasks)
        return result

    with warnings.catch_warnings(record=True) as unawaited:
        warnings.simplefilter("always")
        result = asyncio.run(main())
        gc.collect()
    assert [str(warning.message) for warning in unawaited] == []
    return result, log


def code_of(analysis: Analysis) -> str:
    """Return the converted source of the module ``app.m``."""
    [code] = [code for path, code in converted_sources(analysis).items() if path.name == "m.py"]
    return code


def assert_runs_as_before(analysis: Analysis, function: str) -> None:
    """Assert that a function of ``app.m`` does the same once it is converted, in the same order."""
    before = analysis.facts.symbols.index.modules["app.m"].wrapper.module.code
    assert outcome(code_of(analysis), function, AsyncSession) == outcome(before, function, Session)


# -- what was a coroutine before the run -------------------------------------------------------------------------


GO = "async def go(session: Session):\n    return prepare(session)\n"
PREPARE = "def prepare(session: Session):\n    session.flush()\n    {}\n"
WAIT = "async def wait(coro=None):\n    if coro is not None:\n        return await coro\n"


def prepared(tmp_path: Path, helpers: str, body: str, go: str = GO) -> Analysis:
    """Analyse a function that this run converts, with a coroutine in it, and what calls it."""
    return source_analysis(tmp_path, f"{START}{SCHEDULE}{helpers}{PREPARE.format(body)}{go}")


@pytest.mark.parametrize(
    ("helpers", "body"),
    [
        ("", "schedule(notify(1))"),
        ("", "schedule(coro=notify(1))"),
        ("", "job = notify(1)\n    schedule(job)"),
        ("", "job, n = notify(1), work()\n    schedule(job)\n    return n"),
        ("", "job = None\n    if work():\n        job = notify(1)\n    if job is not None:\n        schedule(job)"),
        ("", "for job in (notify(1), notify(2)):\n        schedule(job)"),
        ("", "[schedule(job) for job in [notify(1), notify(2)]]"),
        ("", "jobs = []\n    jobs += [notify(1)]\n    for job in jobs:\n        schedule(job)"),
        ("", "jobs = [notify(1)]\n    jobs.append(notify(2))\n    for job in jobs:\n        schedule(job)"),
        ("", "for job in [notify(1)]:\n        work()\n    schedule(job)"),
        ("", "for name, job in [('a', notify(1)), ('b', notify(2))]:\n        schedule(job)"),
        ("", "jobs = [notify(1), notify(2)]\n    schedule(jobs[:1][0])\n    schedule(jobs[1])"),
        ("", "jobs = [notify(1)]\n    schedule(list(jobs)[0])"),
        ("", "jobs = []\n    jobs += [notify(1), notify(2)]\n    while jobs:\n        schedule(jobs.pop())"),
        ("", "jobs = {}\n    jobs['a'] = notify(1)\n    schedule(jobs['a'])"),
        ("", "jobs = {'a': notify(1)}\n    for job in jobs.copy().values():\n        schedule(job)"),
        ("", "jobs = {'a': notify(1)}\n    schedule(jobs.get('a'))"),
        ("", "jobs = {'a': notify(1)}\n    for name, job in jobs.items():\n        schedule(job)"),
        ("", "TASKS.append(asyncio.Task(notify(1)))"),
        ("", "TASKS.extend([asyncio.create_task(job) for job in [notify(1), notify(2)]])"),
        ("", "loop = asyncio.get_running_loop()\n    TASKS.append(loop.create_task(notify(1)))"),
        ("def later(coro, n=0):\n    schedule(coro)\n    return n\n", "return later(notify(1), 3)"),
        ("def later(coro):\n    def start():\n        schedule(coro)\n    start()\n", "later(notify(1))"),
        ("def same(coro):\n    return coro\n", "schedule(same(notify(1)))"),
        ("def later(**given):\n    schedule(given['coro'])\n", "later(coro=notify(1))"),
        ("class Tasks:\n    def run(self, coro):\n        schedule(coro)\nBG = Tasks()\n", "BG.run(notify(1))"),
        ("class Start:\n    def __init__(self, coro):\n        schedule(coro)\n", "Start(notify(1))"),
        ("def both(*coros):\n    schedule(all_of(coros))\n", "both(notify(1), notify(2))"),
        ("def both(coros):\n    schedule(all_of(coros))\n", "both([notify(1), notify(2)])"),
        (WAIT, "TASKS.append(asyncio.create_task(wait(notify(1))))"),
        (WAIT, "TASKS.append(asyncio.create_task(wait(coro=notify(1))))"),
    ],
)
def test_a_coroutine_that_code_in_sight_runs(tmp_path: Path, helpers: str, body: str) -> None:
    """It is given to that code as before, also through a parameter, a variable or a container."""
    all_of = "async def all_of(coros):\n    await asyncio.gather(*coros)\n"
    a = prepared(tmp_path, f"{all_of}{helpers}", body)
    assert (names(a), a.entries) == ({"prepare"}, ())
    assert awaited(a) == ["session.flush()", "prepare(session)"]
    calls = body.count("notify(")
    assert [text_at(a, site)[:7] for site in a.run_sites].count("notify(") == calls
    assert_runs_as_before(a, "go")


AFTERWARDS = "async def go(session: Session):\n    job = prepare(session)\n    {}\n"


@pytest.mark.parametrize(
    ("helpers", "body", "go", "text"),
    [
        ("", "made(notify(1))", GO, "`made(...)`"),
        ("", "made([notify(1)][0])", GO, "`made(...)`"),
        ("", "job = notify(1)\n    made(job)", GO, "`made(...)`"),
        ("", "job: object = notify(1)\n    made(job)", GO, "`made(...)`"),
        ("", "if job := notify(1):\n        made(job)", GO, "`made(...)`"),
        ("", "job = notify(1)\n    made(job if work() else None)", GO, "`made(...)`"),
        ("", "jobs = [notify(1)]\n    made([*jobs, 1][0])", GO, "`made(...)`"),
        ("", "made([job for job in [notify(1)] if job][0])", GO, "`made(...)`"),
        ("", "job, *others = notify(1), 2, 3\n    made(job)\n    LOG.append(others)", GO, "`made(...)`"),
        (
            "",
            "job = Job()\n    job.coro = notify(1)\n    return job",
            AFTERWARDS.format("return await getattr(job, 'coro')"),
            "`job.coro`",
        ),
        ("", "return 1, notify(1)", AFTERWARDS.format("made(job[1])"), "`made(...)`"),
        ("", "job = notify(1)\n    return lambda: job", AFTERWARDS.format("return await job()"), "`lambda: job`"),
        ("", "coro = notify(1)\n    coro.close()", GO, "`coro.close`"),
        ("JOBS = []\n", "JOBS.append(notify(1))", AFTERWARDS.format("return await JOBS[0]"), "`JOBS.append(...)`"),
        (
            "class Own:\n    def __init__(self, coro):\n        self.coro = coro\n",
            "return Own(notify(1))",
            AFTERWARDS.format("return await getattr(job, 'coro')"),
            "`self.coro`",
        ),
        ("class Own(Job): ...\n", "return Own(notify(1)) if work() == 8 else None", GO, "`Own(...)`"),
        # One name, for a coroutine and for a result: nothing says which of them it is where.
        (
            "",
            "job = notify(1)\n    schedule(job)\n    job = work()\n    return job + 1",
            GO,
            "`asyncio.create_task(...)`",
        ),
    ],
)
def test_a_coroutine_that_goes_out_of_sight(tmp_path: Path, helpers: str, body: str, go: str, text: str) -> None:
    """The call has one finding, which says where, and no ``await``: what gets the coroutine may run it."""
    a = prepared(tmp_path, helpers, body, go)
    assert (names(a), awaited(a)) == ({"prepare"}, ["session.flush()", "prepare(session)"])
    [entry] = a.entries
    [call] = [item.site for item in a.blocked]
    assert text_at(a, call).startswith("notify(")
    assert (entry.code, entry.line) == ("CV011", call.line)
    assert f"`app.m.prepare` calls the coroutine `app.m.notify` without awaiting it: it goes to {text}" in entry.message
    assert_runs_as_before(a, "go")


BRIDGED = (
    "from kwik import bridge\nfrom kwik.bridge import call_sync, wait\n@router.get('/')\n"
    "async def route(session: Session, ctx: Context):\n    return await call_sync(session, hook, ctx)\n"
)
"""Async code that gives a function to the bridge of kwik, which runs it as a sync one."""
CRUD = "crud_users.get(entity_id=1, context=ctx)"
FIND = f"def find(ctx):\n    return {CRUD}\n"
EMIT = "def hook(ctx): ...\nclass H(Hook):\n    def emit(self, ctx):\n        "
"""The start of a method that a library calls."""


@pytest.mark.parametrize(
    ("source", "converted"),
    [
        (f"def hook(ctx):\n    return bridge.wait({CRUD})\n", []),
        (f"def hook(ctx):\n    return wait(awaitable={CRUD})\n", []),
        (f"def hook(ctx):\n    found = {CRUD}\n    return wait(found)\n", []),
        (f"def hook(ctx):\n    return deep(ctx)\ndef deep(ctx):\n    return wait({CRUD})\n", []),
        (f"{FIND}def hook(ctx):\n    return wait(find(ctx))\n", ["find"]),
        (f"async {FIND}def hook(ctx):\n    return wait(find(ctx))\n", []),
        # A method that a library calls, corrected as its entry says.
        (f"{EMIT}wait({CRUD})\n", []),
        (f"{FIND}{EMIT}wait(find(ctx))\n", ["find"]),
        (f"{FIND}{EMIT}self._go(ctx)\n    def _go(self, ctx):\n        x = find(ctx)\n        wait(x)\n", ["find"]),
    ],
)
def test_a_coroutine_that_the_bridge_runs(tmp_path: Path, source: str, converted: list[str]) -> None:
    """The function that waits for it stays sync, and what it gives to the bridge is a coroutine and no result."""
    a = source_analysis(tmp_path, f"{BRIDGED}{source}")
    assert (names(a), a.entries) == ({*converted}, ())
    assert awaited(a) == [CRUD] * ("find(ctx)" in source)
    again = analyse_(copy_converted(a, tmp_path))
    check_invariants(again)
    assert again.entries == ()


def test_a_function_in_the_bridge_that_does_not_wait(tmp_path: Path) -> None:
    """It stays sync, since nothing awaits what ``call_sync`` returns; what is given to it is another matter."""
    source = (
        f"{BRIDGED.replace('hook, ctx', 'hook, other')}{FIND}def hook(done):\n    find(1)\ndef other():\n    find(1)\n"
    )
    a = source_analysis(tmp_path, source)
    assert (names(a), codes(a)) == ({"find", "other"}, ["CV022"])
    assert blocked(a) == [("other", "CV022"), ("find(1)", "CV030")]


def test_a_method_that_waits_for_one_of_two_coroutines(tmp_path: Path) -> None:
    """The other one still reaches it from code that a library calls."""
    a = source_analysis(tmp_path, f"{BRIDGED}{FIND}{EMIT}wait(find(ctx))\n        find(ctx)\n")
    assert codes(a) == ["CV031"]


@pytest.mark.parametrize(
    ("helpers", "body"),
    [
        ("class Out(BaseModel):\n    n: int\n", "made(Out(n=notify(1)))"),
        ("class Own(ValueError): ...\n", "raise Own(notify(1))"),
        ("", "raise RuntimeError('a', notify(1))"),
        ("", "setattr(notify(1), 'n', 1)"),
        ("from kwik.models import Base\nclass Row(Base): ...\n", "session.add(Row(n=notify(1)))"),
    ],
)
def test_a_coroutine_where_only_a_result_can_be(tmp_path: Path, helpers: str, body: str) -> None:
    """What makes data, or an exception, of it needs the result: the call is awaited."""
    a = prepared(tmp_path, helpers, body)
    assert ("notify(1)" in awaited(a), codes(a)) == (True, [])


@pytest.mark.parametrize("returned", ["{'n': notify(1)}", "[notify(1), 2]", "{'a': [notify(1)]}"])
def test_what_a_route_returns(tmp_path: Path, returned: str) -> None:
    """FastAPI makes a response of it, and awaits nothing in it."""
    a = source_analysis(tmp_path, f"{START}{ROUTE}session.flush()\n    return {returned}\n")
    assert ("notify(1)" in awaited(a), codes(a)) == (True, [])
    a = source_analysis(tmp_path, f"{START}{ROUTE}session.flush()\n    return made({returned})\n")
    assert codes(a) == ["CV011"]


@pytest.mark.parametrize(
    ("body", "go"),
    [
        ("jobs = {}\n    jobs['a'] = notify(1)\n    return jobs", "return await job['a']"),
        ("return 1, notify(1)", "return await job[1]"),
        ("return [notify(n) for n in 'ab']", "return await asyncio.gather(*job)"),
    ],
)
def test_a_coroutine_that_the_callers_await(tmp_path: Path, body: str, go: str) -> None:
    """The function gives it to them in a container, as before."""
    a = prepared(tmp_path, "", body, AFTERWARDS.format(go))
    assert (names(a), awaited(a), a.entries) == ({"prepare"}, ["session.flush()", "prepare(session)"], ())
    assert_runs_as_before(a, "go")


def test_the_annotations_around_a_coroutine_that_goes_out_of_sight(tmp_path: Path) -> None:
    """They change like others in code that is not converted, unless it cannot await: then it was reported before."""
    keep = "    job = Job()\n    job.coro = notify(1)\n    return job\n"
    a = source_analysis(tmp_path, f"{START}@router.get('/')\ndef route(session: Session):\n{keep}")
    assert (a.retyped_functions, a.blocked) == ({"app.m.route": ("session",)}, ())
    held = f"def held(session: Session):\n{keep.replace('notify(1)', 'start(session)')}"
    source = f"{START}{STARTED.format('notify(n)')}{held}{ROUTE}list(map(held, [session]))\n    return start(session)\n"
    a = source_analysis(tmp_path, source)
    assert blocked(a) == [("start(session)", "CV030")]
    assert "app.m.held" not in a.retyped_functions


def test_the_place_where_a_coroutine_goes_out_of_sight(tmp_path: Path) -> None:
    """It may be in another function, of another module."""
    keep = "def keep(coro):\n    made(\n        coro)\n"
    a = prepared(tmp_path, keep, "keep(notify(1))")
    line = a.facts.symbols.index.modules["app.m"].wrapper.module.code.splitlines().index("    made(") + 1
    assert f"it goes to `made(...)` in line {line}:" in a.entries[0].message
    source = f"{START}from app.other import keep\n{PREPARE.format('keep(notify(1))')}{GO}"
    a = source_analysis(tmp_path, source, other=keep)
    assert "it goes to `made(...)` in line" in a.entries[0].message
    assert "of `app.other`" in a.entries[0].message


OWN = """class Row:
    name = 'a'
class Tasks:
    def create_task(self, value=None, *, title='', owner=None):
        LOG.append((title, owner.name if owner else value))
    start_soon = create_task
    def run_until_complete(self, value):
        return value + 1
tasks = Tasks()
"""


@pytest.mark.parametrize(
    "body",
    [
        "owner = session.scalar(Row())\n    tasks.create_task(title='a', owner=owner)",
        "owner = session.scalar(Row())\n    tasks.create_task(title=owner.name, owner=owner)",
        "tasks.create_task(owner=session.scalar(Row()))",
        "value = session.scalar(2)\n    tasks.create_task(value)",
        "value = session.scalar(2)\n    tasks.start_soon(value)",
        "return tasks.run_until_complete(notify(2))",
        "asyncio.create_task(notify(1), name=session.scalar('a'))",
        "name = session.scalar('a')\n    asyncio.create_task(coro=notify(1), name=name)",
    ],
)
def test_a_method_that_has_the_name_of_one_that_runs_a_coroutine(tmp_path: Path, body: str) -> None:
    """A method of the project gets values, and so does each other argument of what runs one."""
    a = prepared(tmp_path, OWN, body)
    scalars = body.count("scalar(")
    assert sum(text.startswith("session.scalar(") for text in awaited(a)) == scalars
    assert (names(a), codes(a)) == ({"prepare"}, [])
    assert ("notify(2)" in awaited(a)) == (not scalars)
    if scalars:
        assert_runs_as_before(a, "go")


SERVICE = """class Service:
    def __init__(self, repo): self.repo = repo
    def add(self, session: Session):
        owner = session.scalar(1)
        self.repo.create_task(owner)
"""
HAS_ONE = "class Repo:\n    def create_task(self, owner):\n        return owner.name\n"


@pytest.mark.parametrize(
    ("use", "is_awaited"),
    [
        ("tasks.create_task(owner)", False),
        ("tasks.create_task(coro=owner)", False),
        ("tasks.start_soon(owner)", False),
        ("tasks.create_task(title='a', owner=owner)", True),
        ("tasks.create_task(made(), owner)", True),
        ("tasks.create_task(owner)\n    made(owner.name)", True),
    ],
)
@pytest.mark.parametrize("made", ["made()", "vendor.Client()"])
def test_a_method_of_an_object_that_is_not_known(tmp_path: Path, use: str, made: str, *, is_awaited: bool) -> None:
    """
    Its name says that it may run its first argument, unless that is read as a result.

    What a session gave was a result before the conversion, so this one is not certain.
    """
    a = prepared(tmp_path, "import vendor\n", f"tasks = {made}\n    owner = session.scalar(1)\n    {use}")
    assert ("session.scalar(1)" in awaited(a), codes(a)) == (is_awaited, [] if is_awaited else ["CV011"])
    if not is_awaited:
        assert (
            "calls the coroutine `AsyncSession.scalar` without awaiting it: it goes to `tasks." in a.entries[0].message
        )


def test_a_result_of_kwik_that_a_method_with_such_a_name_gets(tmp_path: Path) -> None:
    """It is the same for a coroutine of kwik, also in the second run; one that was a coroutine before is run."""
    body = f"owner = {KWIK}\n    made().create_task(owner)\n    made().create_task(notify(1))"
    a = source_analysis(tmp_path / "one", f"{START}{ROUTE}{body}\n")
    assert (names(a), blocked(a)) == ({"route"}, [(KWIK, "CV011")])
    assert list(a.run_sites.values()) == ["app.m.notify"]
    again = analyse_(copy_converted(a, tmp_path / "two"))
    assert [entry.message for entry in again.entries] == [entry.message for entry in a.entries]


@pytest.mark.parametrize(
    "service",
    [
        f"{SERVICE}{ROUTE}Service(Repo()).add(session)\n",
        f"def run(repo, session: Session):\n    repo.create_task(session.scalar(1))\n{ROUTE}run(made(), session)\n",
        f"{ROUTE}repo = made()\n    repo.create_task(owner=1, coro=session.scalar(1))\n",
    ],
)
def test_a_method_of_the_project_whose_object_is_not_known(tmp_path: Path, service: str) -> None:
    """When a class of the project has a method of that name, it is no more likely to be that of a library."""
    a = source_analysis(tmp_path, HAS_ONE + service)
    assert ("session.scalar(1)" in awaited(a), a.entries, a.run_sites) == (True, (), {})


@pytest.mark.parametrize(
    "start",
    [
        "async with asyncio.TaskGroup() as tg:\n        tg.create_task({})",
        "tg = asyncio.TaskGroup()\n    async with tg:\n        tg.create_task({})",
        "loop = asyncio.get_running_loop()\n    loop.create_task({})",
        "asyncio.get_running_loop().create_task({})",
    ],
)
def test_a_coroutine_that_a_task_group_runs(tmp_path: Path, start: str) -> None:
    """What the object comes from says that it is none of the project, also when that has a method of the name."""
    for call in (KWIK, "session.scalar(1)", "notify(1)"):
        code = f"async def go(session: Session):\n    {start.format(call)}\n"
        a = source_analysis(tmp_path, f"{HAS_ONE}{START}{code}")
        assert (codes(a), call in awaited(a)) == ([], False)


@pytest.mark.parametrize(
    ("tasks", "code"),
    [("made()", "CV011"), ("Client()", None), ("asyncio", None)],
)
def test_a_coroutine_that_a_method_of_the_project_may_get(tmp_path: Path, tasks: str, code: str | None) -> None:
    """There, a coroutine has its question, but for an object whose class is known."""
    helpers = f"{HAS_ONE}from vendor import Client\ndef tasks_of(x) -> Client: ...\n"
    tasks = "tasks_of(1)" if tasks == "Client()" else tasks
    a = prepared(tmp_path, helpers, f"tasks = {tasks}\n    tasks.create_task(notify(1))")
    assert codes(a) == ([] if code is None else [code])
    assert ("notify(1)" in {text_at(a, site) for site in a.run_sites}) == (code is None)


@pytest.mark.parametrize(
    "stub",
    [
        "class Runner(Protocol):\n    def run(self, coro): ...\n",
        "class Runner:\n    def run(self, coro):\n        raise NotImplementedError\n",
    ],
)
def test_a_method_that_is_only_there_for_others(tmp_path: Path, stub: str) -> None:
    """What takes its place may run the coroutine."""
    use = "def use(session: Session, r: Runner):\n    session.flush()\n    r.run(notify(1))\n"
    use += f"{ROUTE}use(session, made())\n"
    a = source_analysis(tmp_path, f"from typing import Protocol\n{START}{stub}{use}")
    assert (codes(a), [text_at(a, item.site) for item in a.blocked]) == (["CV011"], ["notify(1)"])


# -- what becomes a coroutine in this run ------------------------------------------------------------------------


STARTED = "def start(session: Session, n=2):\n    session.commit()\n    return {}\n"
NAMED = {
    "job": "job = None\n    if n:\n        job = notify(n)\n    ",
    "task": "task = asyncio.create_task(notify(n))\n    ",
}
IN_ROUTE = "async def go(session: Session):\n    {}\n"
LATER = "session.flush()\n    return await task"


@pytest.mark.parametrize(
    ("result", "body", "is_awaited"),
    [
        # What it gives is still to be awaited: the caller gets it from the coroutine that the function is now.
        ("asyncio.create_task(notify(n))", f"task = start(session)\n    {LATER}", True),
        ("asyncio.get_running_loop().run_in_executor(None, work)", f"task = start(session)\n    {LATER}", True),
        ("asyncio.gather(notify(n), notify(3))", f"task = start(session)\n    {LATER}", True),
        (
            "asyncio.create_task(notify(n))",
            "tasks = [start(session), start(session, 3)]\n    return await asyncio.gather(*tasks)",
            True,
        ),
        ("asyncio.create_task(notify(n))", "return await asyncio.gather(start(session), start(session, 3))", True),
        (
            "asyncio.create_task(notify(n))",
            "task = start(session)\n    await asyncio.wait_for(task, 1)\n    return task.result()",
            True,
        ),
        ("asyncio.create_task(notify(n)) if n else notify(n)", f"task = start(session)\n    {LATER}", True),
        ("inner(session)", f"task = start(session)\n    {LATER}", True),
        ("plain()", f"task = start(session)\n    {LATER}", True),
        # It gives the same as before when it is awaited later: the coroutine is one of its own now.
        ("notify(n)", "task = start(session)\n    return await task", False),
        ("notify(n) if n else None", "task = start(session)\n    return await task", False),
        ("job", "task = start(session)\n    return await task", False),
        ("task", f"task = start(session)\n    {LATER}", True),
        ("notify(n)", "schedule(start(session))", False),
        ("same(session)", "return await asyncio.gather(start(session), start(session, 3))", False),
    ],
)
def test_a_function_that_gave_something_to_await(tmp_path: Path, result: str, body: str, *, is_awaited: bool) -> None:
    """Once it is a coroutine itself, it is awaited where it is called, unless it only gives back what it awaits."""
    helpers = "def inner(session: Session):\n    session.commit()\n    return asyncio.create_task(notify(2))\n"
    helpers += "def same(session: Session):\n    session.commit()\n    return notify(2)\n"
    helpers += "def plain():\n    return notify(2)\n"
    start = STARTED.format(result).replace("return ", f"{NAMED.get(result, '')}return ")
    a = source_analysis(tmp_path, f"{START}{SCHEDULE}{helpers}{start}{IN_ROUTE.format(body)}")
    assert "start" in names(a)
    assert a.entries == ()
    calls = [text for text in awaited(a) if text.startswith("start(")]
    assert len(calls) == (body.count("start(") if is_awaited else 0)
    assert_runs_as_before(a, "go")


def test_a_function_that_is_converted_because_it_holds_one(tmp_path: Path) -> None:
    """It has to await what gives the task, also when nothing else in it is a coroutine."""
    hold = "def hold(session: Session):\n    task = start(session)\n    return asyncio.gather(task)\n"
    source = f"{START}{STARTED.format('asyncio.create_task(notify(n))')}{hold}"
    a = source_analysis(
        tmp_path, f"{source}{IN_ROUTE.format('task = hold(session)' + chr(10) + '    return await task')}"
    )
    assert (names(a), a.entries) == ({"start", "hold"}, ())
    assert awaited(a) == ["session.commit()", "start(session)", "hold(session)"]
    assert_runs_as_before(a, "go")


def test_what_was_a_coroutine_of_a_function_that_becomes_one(tmp_path: Path) -> None:
    """It may go out of sight like that of a function that was one before; a result may not."""
    go = AFTERWARDS.format("return await getattr(job, 'coro')")
    a = prepared(
        tmp_path, STARTED.format("notify(n)"), "job = Job()\n    job.coro = start(session)\n    return job", go
    )
    assert blocked(a) == [("start(session)", "CV011")]
    assert_runs_as_before(a, "go")
    a = prepared(
        tmp_path, STARTED.format("session.scalar(n)"), "job = Job()\n    job.coro = start(session)\n    return job.coro"
    )
    assert (awaited(a)[-2:], a.blocked) == (["start(session)", "prepare(session)"], ())
    assert_runs_as_before(a, "go")


def test_a_function_under_another_name_that_gave_something_to_await(tmp_path: Path) -> None:
    """Its task is lost where only the coroutine is awaited in its place, which the finding of a table says."""
    for result, is_reported in (("asyncio.create_task(notify(n))", True), ("notify(n)", False)):
        source = f"{START}{STARTED.format(result)}"
        body = "fn = start\n    task = fn(session)\n    return await task"
        a = source_analysis(tmp_path, f"{source}{IN_ROUTE.format(body)}")
        assert ("fn(session)" in awaited(a), a.entries) == (is_reported, ())
        assert_runs_as_before(a, "go")
        table = f"TABLE = [start]\n{ROUTE}return start(session)\n"
        body = "task = TABLE[0](session)\n    return await task"
        # A second run cannot tell: what is in the table is awaited now, and that gives the task.
        a = analyse_(tmp_path, project(tmp_path, {"src/app/m.py": f"{HEADER}{source}{table}{IN_ROUTE.format(body)}"}))
        check_invariants(a)
        assert codes(a) == ["CV022"] * is_reported


# -- code that is written after a conversion ---------------------------------------------------------------------


OWN_IMPORT = "from sqlalchemy.orm import Session\n"
"""What the first run takes away with its last use."""
READ = "def count(session: Session, n=2):\n    session.flush()\n    return session.scalar(n)\n"
SAVE = "def save(session: Session, n):\n    session.flush()\n    return n + 1\n"
PAIR = "def pair(session: Session):\n    session.flush()\n    return 1, 2\n"


@pytest.mark.parametrize(
    "body",
    [
        "count(session)",
        "return count(session)",
        "return count(session) + count(session, 3)",
        "n = count(session)\n    return n",
        "n = count(session)\n    log(n)\n    return n * 2",
        "n = 1\n    n += count(session)\n    return n",
        "return save(session, count(session))",
        "return save(session, n=count(session))",
        "session.scalar(count(session))\n    return 1",
        "return str(count(session)).strip()",
        "if count(session) > 1:\n        return 5",
        "return 5 if count(session) else 6",
        "return f'{count(session)}'",
        "n, m = pair(session)\n    return n - m",
        "return list(pair(session))",
        "n, job = count(session), notify(2)\n    schedule(job)\n    return n * 2",
        "for n in [count(session)]:\n        LOG.append(n + 1)\n    for n in [notify(2)]:\n        schedule(n)",
        "for n, m in [(count(session), 2)]:\n        LOG.append(n + m)",
        "rows = [count(session, n) for n in (1, 2)]\n    return sum(rows)",
        "rows = [count(session, n) for n in (1, 2)]\n    t = 0\n    for row in rows:\n        t += row\n    return t",
        "return max(count(session, n) for n in (1, 2)) if work() == 8 else len([count(session)])",
        "return ', '.join([str(count(session))])",
        "[count(session, n) for n in (1, 2)]",
    ],
)
def test_code_that_goes_on_after_a_conversion(tmp_path: Path, body: str) -> None:
    """It is written as if nothing were a coroutine: each call that needs a result gets its ``await``."""
    code = f"{START}{SCHEDULE}def log(n):\n    LOG.append(n)\n{READ}{SAVE}{PAIR}"
    first = source_analysis(tmp_path / "one", f"{code}{ROUTE}save(session, count(session))\n    pair(session)\n")
    root = copy_converted(first, tmp_path / "two")
    path = root / "src/app/m.py"
    later = f"@router.get('/')\ndef go(session: Session):\n    session.flush()\n    {body}\n"
    path.write_text(f"{path.read_text()}{OWN_IMPORT}{later}")
    a = analyse_(root)
    check_invariants(a)
    assert_nothing_left(a)
    is_read_at_once = "max(" in body
    assert (names(first), names(a)) == ({"count", "pair", "save", "route"}, {"go"})
    assert codes(a) == []
    assert [code for _, code in blocked(a)] == ["CV034"] * is_read_at_once
    assert outcome(code_of(a), "go", AsyncSession) == outcome(
        f"{code}{later}".replace("@router.get('/')\n", ""), "go", Session
    )


def test_new_code_whose_call_goes_out_of_sight(tmp_path: Path) -> None:
    """Then the finding asks, since the same code may be there to run a coroutine later."""
    first = source_analysis(tmp_path / "one", f"{READ}{ROUTE}count(session)\n")
    root = copy_converted(first, tmp_path / "two")
    path = root / "src/app/m.py"
    later = "@router.get('/')\ndef go(session: Session):\n    session.flush()\n    made({'n': count(session)})\n"
    path.write_text(f"{path.read_text()}{OWN_IMPORT}{later}")
    a = analyse_(root)
    check_invariants(a)
    assert_nothing_left(a)
    assert (names(a), awaited(a), blocked(a)) == ({"go"}, ["session.flush()"], [("count(session)", "CV011")])


MANY = 400
SECONDS = 4


def test_one_variable_that_is_awaited_many_times(tmp_path: Path) -> None:
    """The code of the function is read once for it."""
    body = "    job = session.scalar(1)\n    await job\n" * MANY
    symbols = project(
        tmp_path, {"src/app/m.py": f"{HEADER}async def go(session: Session):\n{body}", "pyproject.toml": ""}
    )
    roots = roots_of(tmp_path, symbols)
    start = time.process_time()
    a = analyse(symbols, roots, Config.load(tmp_path), symbols.manifest)
    assert time.process_time() - start < SECONDS
    assert (len(a.run_sites), a.await_sites) == (MANY, {})
