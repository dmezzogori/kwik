"""Tests for the functions that may be given an async session where nothing in sight says so."""

from pathlib import Path

import pytest
from kwik_migrate.convert.analysis import Analysis
from kwik_migrate.convert.report_state import report
from kwik_migrate.report import Entry

from .snippets import HEADER, KWIK, LOAD, ROUTE, codes, names, source_analysis

PUT = "def put(session: Session, x):\n    session.execute(x)\n"
RETRY = "def with_retry(fn, *args):\n    return fn(*args)\n"
OWN = "    session.scalar(1)\n"
GO = f"{ROUTE}session.scalar(1)\n    {{}}\n"
SERVICE = "class Notes:\n    def put(self, session: Session, x):\n        session.execute(x)\n"
SAVE = "def save({}, session: Session):\n    svc.put(session, 1)\n"
HOLDER = "class Notes:\n    def __init__(self, session: Session): self.session = session\n"
HOLDER += "    def put(self, x):\n        self.session.execute(x)\n"


def kept(analysis: Analysis) -> list[Entry]:
    """Return the entries for the functions that stay sync and use a session."""
    found = report(analysis, analysis.facts.config)
    return [entry for entry in found if entry.code == "CV021"]


def line_of(source: str, text: str) -> int:
    """Return the number of the last line of a module with some code in it."""
    return max(n for n, line in enumerate((HEADER + source).splitlines(), 1) if text in line)


# -- a function that code out of sight may call ----------------------------------------------------------------


@pytest.mark.parametrize(
    ("source", "call"),
    [
        (f"{PUT}{RETRY}{GO.format('with_retry(put, session, 1)')}", "with_retry(put, session"),
        (f"{PUT}{GO.format('made(put, session, 1)')}", "made(put, session"),
        (f"{PUT}{GO.format('made().add(partial(put, session))')}", "partial(put, session)"),
        (f"{PUT}{GO.format('made(put, ctx)')}", "made(put, ctx)"),
        (f"{PUT}T = {{'a': put}}\n{GO.format('T[made()](session, 1)')}", "T[made()](session"),
        (f"{PUT}STEPS = (put,)\n{GO.format('for step in STEPS: step(session, 1)')}", "step(session"),
        (
            f"{PUT}{RETRY}def go(db: Session):\n    with_retry(put, db, 1)\n{GO.format('go(session)')}",
            "with_retry(put, db",
        ),
        (
            f"{SERVICE}{SAVE.format('svc')}{GO.format('save(Notes(), session)')}",
            "svc.put(",
        ),
        (
            (
                "from typing import Protocol\nclass Putter(Protocol):\n    def put(self, session: Session, x): ...\n"
                f"{SERVICE}{SAVE.format('svc: Putter')}{GO.format('save(Notes(), session)')}"
            ),
            "svc.put(",
        ),
        (f"{SERVICE}T = {{'a': Notes}}\n{GO.format('T[made()]().put(session, 1)')}", "T[made()]()"),
        (f"{HOLDER}T = [Notes]\n{GO.format('all_ = [Notes(session)]; all_[0].put(1)')}", "all_[0].put(1)"),
        (
            (
                f"{PUT}def run(engine, fn):\n    with session_scope(engine=engine) as db:\n"
                "        db.scalar(1)\n        fn(db, 1)\n"
                f"{GO.format('run(create_engine(1), put)')}"
            ),
            "fn(db, 1)",
        ),
    ],
)
def test_a_function_that_may_be_given_an_async_session(tmp_path: Path, source: str, call: str) -> None:
    """Its entry says so, and names the place that gives one away."""
    a = source_analysis(tmp_path, source)
    assert "put" not in names(a)
    [entry] = kept(a)
    assert entry.message.endswith(f"in line {line_of(source, call)}"), entry.message
    assert entry.severity == "edit"
    assert "gives an async session to what may be this function, or may call it" in entry.message
    assert "`async_roots`" in (entry.fix or "")


@pytest.mark.parametrize(
    "source",
    [
        PUT,  # nothing names it
        (
            f"{SERVICE.replace('put', 'run')}async def leaf(): ...\ndef go(session: Session):\n    session.flush()\n"
            f"    asyncio.run(leaf(session))\n{GO.format('go(session)')}"
        ),
        f"{PUT}{RETRY}def main():\n    with_retry(put, Session(eng), 1)\n",
        f"{PUT}T = {{'a': put}}\ndef main():\n    T['a'](Session(eng), 1)\n",
        f"{PUT}T = {{'a': put}}\n",
        f"{SERVICE}def main(svc):\n    svc.put(Session(eng), 1)\n",
        f"{SERVICE}{GO.format('made().get(session)')}",
        f"{SERVICE}def go(**options):\n    options = options or {{'a': 1}}\n    return options.put('a')\n",
        (
            f"import vendor\n{SERVICE}def go(client: vendor.Client, session: Session):\n    client.put(session, 1)\n"
            f"{GO.format('go(made(), session)')}"
        ),
    ],
)
def test_a_function_that_nothing_gives_an_async_session(tmp_path: Path, source: str) -> None:
    """Then it is a question as before."""
    [entry] = kept(source_analysis(tmp_path, source))
    assert (entry.severity, "nothing in sight runs it in the event loop" in entry.message) == ("review", True)


@pytest.mark.parametrize(
    ("decorator", "line"),
    [
        ("@functools.singledispatch\ndef base(session: Session, x): ...\n@base.register\n", "@base.register"),
        ("ALL = []\ndef on(fn):\n    ALL.append(fn)\n    return fn\n@on\n", "ALL.append(fn)"),
        ("@wrap\n", "@wrap"),
    ],
)
def test_a_function_that_its_decorator_gives_away(tmp_path: Path, decorator: str, line: str) -> None:
    """What calls it may have an async session."""
    source = f"{decorator}{PUT}{GO.format('')}"
    [entry] = kept(source_analysis(tmp_path, source))
    assert (entry.severity, f"in line {line_of(source, line)}," in entry.message) == ("edit", True), entry.message
    assert "a decorator gives it to other code" in entry.message


def test_a_table_with_a_converted_function_and_one_that_stays(tmp_path: Path) -> None:
    """The entry of the table names the first one, and the second has its own."""
    one = "def one(ctx: Context):\n    return crud_users.get(entity_id=1, context=ctx)\n"
    source = f"{one}def two(ctx: Context):\n    ctx.session.flush()\nSTEPS = (one, two)\n"
    source += f"def go(ctx: Context):\n    for step in STEPS:\n        step(ctx)\n{ROUTE}go(ctx)\n"
    a = source_analysis(tmp_path, source)
    assert (names(a), codes(a)) == ({"one"}, ["CV022"])
    [entry] = kept(a)
    assert "`app.m.two`" in entry.message
    assert (
        "`app.m.go` gives an async session to what may be this function, or may call it, "
        f"in line {line_of(source, 'step(ctx)')}" in entry.message
    )


def test_a_function_that_follows_the_advice(tmp_path: Path) -> None:
    """As an async root it is converted, and its entry goes."""
    source = f"{HEADER}{PUT}{RETRY}{GO.format('with_retry(put, session, 1)')}"
    from .conftest import analyse_, project  # noqa: PLC0415

    settings = '[tool.kwik-migrate]\nasync_roots = ["app.m.put"]\n'
    a = analyse_(tmp_path, project(tmp_path, {"src/app/m.py": source, "pyproject.toml": settings}))
    assert "put" in names(a)
    assert kept(a) == []


# -- a parameter that is called with one -----------------------------------------------------------------------


@pytest.mark.parametrize(
    ("source", "call"),
    [
        (f"def run(session: Session, job):\n{OWN}    job(session)\n{ROUTE}run(session, made())\n", "job(session)"),
        (
            (
                "from collections.abc import Callable\ndef run(engine, job: Callable[[Session], None]):\n"
                f"    with session_scope(engine=engine) as session:\n    {OWN}        job(session)\n"
                f"{ROUTE}run(made(), made())\n"
            ),
            "job(session)",
        ),
        (
            f"def run(session: Session, job):\n    return job(session, 1)\n{ROUTE}run(session, made())\n",
            "job(session, 1)",
        ),
        (f"def run(ctx: Context, job):\n    return job(ctx)\n{ROUTE}run(ctx, made())\n", "job(ctx)"),
        (
            f"def make(job):\n    async def life(session: Session):\n    {OWN}        job(session)\n    return life\n",
            "job(session)",
        ),
        (
            f"def run(session: Session, job):\n{OWN}    x = job(session)\n    made(x)\n{ROUTE}run(session, made())\n",
            "job(session)",
        ),
        (
            f"{LOAD}def run(session: Session, job):\n{OWN}    job(session)\n{ROUTE}run(session, lambda s: 1)\n",
            "job(session)",
        ),
    ],
)
def test_a_parameter_that_is_called_with_an_async_session(tmp_path: Path, source: str, call: str) -> None:
    """It has to be a coroutine function, and the call an ``await``: there is one finding for the call."""
    a = source_analysis(tmp_path, source)
    [entry] = a.entries
    assert (entry.code, entry.severity, entry.line) == ("CV011", "review", line_of(source, call))
    assert "gives an async session to its parameter `job`, and does not await it" in entry.message
    assert "`async def`" in (entry.fix or "")
    assert kept(a) == []


@pytest.mark.parametrize(
    "source",
    [
        f"async def run(session: Session, job):\n{OWN}    await job(session)\n",
        f"async def run(session: Session, job):\n{OWN}    x = job(session)\n    await x\n",
        f"async def run(session: Session, job):\n{OWN}    asyncio.create_task(job(session))\n",
        (
            "import inspect\nasync def run(session: Session, job):\n"
            f"{OWN}    if inspect.iscoroutinefunction(job):\n        await job(session)\n"
            "    else:\n        job(session)\n"
        ),
        (
            "import inspect\nasync def run(session: Session, job):\n"
            f"{OWN}    x = job(session)\n    if inspect.isawaitable(x):\n        await x\n"
        ),
        f"async def run(session: Session, job):\n{OWN}    async with job(session): ...\n",
        f"def run(session: Session, job):\n{OWN}    job(1)\n{ROUTE}run(session, made())\n",
        "def run(job):\n    job(Session(eng))\ndef main():\n    run(made())\n",
        f"def run(session: Session, repo_cls):\n{OWN}    return repo_cls(session)\n{ROUTE}run(session, made())\n",
        (
            "class Repo:\n    def __init__(self, session): ...\n"
            f"def run(session: Session, make):\n{OWN}    return make(session)\n"
            f"{ROUTE}run(session, Repo)\n"
        ),
        f"def run(session: Session, make: type[Hook]):\n{OWN}    return make(session)\n{ROUTE}run(session, Hook)\n",
        (
            f"@wrap\ndef other(): ...\ndef deco(fn):\n    def inner(session: Session):\n        return fn(session)\n"
            f"    return inner\n@deco\ndef leaf(session: Session):\n{OWN}{ROUTE}leaf(session)\n"
        ),
    ],
)
def test_a_parameter_whose_call_is_right(tmp_path: Path, source: str) -> None:
    """It is awaited or run, has no async session, makes an object, or is a function that is known."""
    a = source_analysis(tmp_path, source)
    assert codes(a) == []


def test_a_parameter_that_known_functions_are_given(tmp_path: Path) -> None:
    """Each of them has its finding: the one that becomes a coroutine where it is given, the other its own."""
    source = f"{LOAD.replace('()', '(session, x)', 1)}{PUT}{RETRY.replace('*args', 'session')}"
    source = source.replace("fn(session)", "fn(session, 1)")
    a = source_analysis(tmp_path, f"{source}{GO.format('with_retry(load, session), with_retry(put, session)')}")
    assert KWIK in source
    assert (names(a), codes(a)) == ({"load", "route"}, ["CV022"])
    assert ["`app.m.put`" in entry.message for entry in kept(a)] == [True]
