"""Tests for what a person or an installer starts: how an entry says to start a coroutine there, and what it may do."""

from pathlib import Path

import pytest
from kwik_migrate.convert import findings
from kwik_migrate.report import Entry

from .snippets import Project, convert_files

IMPORTS = (
    "import sys\nimport time\nimport click\nimport typer\nfrom contextlib import asynccontextmanager\n"
    "from kwik.crud import crud_users\nfrom vendor import other\n"
)
GET = "crud_users.get(entity_id=1, context=None)"
MAIN = f"def main():\n    {GET}\n"
LOAD = f"def load(name, *, twice=False):\n    {GET}\n"
BLOCK = 'if __name__ == "__main__":\n    '
MAKE = "make a runner once, `runner = AsyncRunner(Settings)` from `kwik.runner` with your settings class; "
RUNNER = "from kwik.runner import AsyncRunner\nfrom app.config import Settings\nrunner = AsyncRunner(Settings)\n"


def convert_(tmp_path: Path, source: str, settings: str = "", **files: str) -> Project:
    """Convert a module ``app.m``, of which nothing says that the event loop runs it."""
    others = {f"src/app/{name}.py": text for name, text in files.items()}
    return convert_files(tmp_path, {"pyproject.toml": settings, "src/app/m.py": IMPORTS + source} | others)


def line_of(entry: Entry, source: str) -> str:
    """Return the line of the source that an entry is at."""
    return (IMPORTS + source).splitlines()[entry.line - 1].strip()


@pytest.mark.parametrize(
    ("source", "fix"),
    [
        (f"{MAIN}{BLOCK}main()\n", "call `runner.script(main)` in its place"),
        # ``script`` ends the process, and gives nothing back.
        (f"{MAIN}{BLOCK}main()\n    print(1)\n", "call `runner.run(main)` in its place"),
        (f"{MAIN}{BLOCK}sys.exit(main())\n", "call `runner.run(main)` in its place"),
        (f"{LOAD}{BLOCK}load(sys.argv[1])\n", "call `runner.run(load, sys.argv[1])` in its place"),
        (f"{LOAD}{BLOCK}print(load('a', twice=True))\n", "call `runner.run(load, 'a', twice=True)` in its place"),
        (f"{LOAD}{BLOCK}load({'other(1), ' * 9}1)\n", "call `runner.run(load, ...)` in its place"),
        # A block that does more than to call one function.
        (
            f"{MAIN}{LOAD}{BLOCK}load(1)\n    main()\n",
            "move the block to an `async def`, and call `runner.script(...)` with",
        ),
        (f"{BLOCK}{GET}\n", "move the block to an `async def`, and call `runner.script(...)` with it"),
        (
            f"@asynccontextmanager\nasync def scope():\n    yield 1\n{BLOCK}with scope() as one:\n        {GET}\n",
            "move the block to an `async def`, and call `runner.script(...)` with it",
        ),
        (
            f"@asynccontextmanager\nasync def scope():\n    yield 1\n{BLOCK}with scope():\n        print(1)\n",
            "move the block to an `async def`, and call `runner.script(...)` with it",
        ),
        (
            (
                "class Unit:\n    async def __aenter__(self): ...\n    async def __aexit__(self, *_): ...\n"
                f"{BLOCK}with Unit():\n        print(1)\n"
            ),
            "move the block to an `async def`, and call `runner.script(...)` with it",
        ),
    ],
)
def test_how_to_start_a_script(tmp_path: Path, source: str, fix: str) -> None:
    """No application of 1.x has a runner, so the entry says how to make one, in this run and in the next."""
    result = convert_(tmp_path / "first", source)
    [entry] = result.entries
    assert (entry.code, entry.severity) == ("CV022", "edit")
    assert (entry.fix or "").startswith(MAKE + fix)
    again = convert_(tmp_path / "again", result.files["src/app/m.py"].removeprefix(IMPORTS)).entries
    assert {one.severity for one in again} == {"edit"}
    # Of several calls, each has an entry then.
    assert [(one.fix, one.line) for one in again] == [(entry.fix, entry.line)] or len(again) > 1


def test_the_runner_of_the_setting(tmp_path: Path) -> None:
    """There is one already, which tasks have."""
    settings = '[tool.kwik-migrate]\nrunner = "app.run:jobs"\n'
    [entry] = convert_(tmp_path, f"{MAIN}{BLOCK}main()\n", settings, run="jobs = 1\n").entries
    assert entry.fix == "call `jobs.script(main)` in its place, with `jobs` of `app.run`"


def test_an_entry_point(tmp_path: Path) -> None:
    """A setting cannot hold a call, so a plain function has to be there."""
    settings = '[project.scripts]\nrun = "app.m:main"\n[project.entry-points."vendor.hooks"]\nhook = "app.m:load"\n'
    fixes = {entry.fix for entry in convert_(tmp_path, f"{MAIN}{LOAD}", settings).entries}
    name = "name a plain function there that returns "
    assert fixes == {f"{MAKE}{name}`runner.run(main)`", f"{MAKE}{name}`runner.run(load, name, twice=twice)`"}


COMMANDS = [
    ("typer", f"cli = typer.Typer()\n@cli.command()\ndef count(kind: str, twice: bool = False):\n    {GET}\n"),
    ("typer", f"cli = typer.Typer()\n@cli.callback()\ndef count(kind, twice):\n    {GET}\n"),
    (
        "click",
        f"@click.command()\n@click.option('--kind')\n@click.option('--twice')\ndef count(kind, twice):\n    {GET}\n",
    ),
    ("click", f"@click.group()\ndef cli(): ...\n@cli.command('n')\ndef count(kind, twice):\n    {GET}\n"),
    ("typer", f"from app.base import cli\n@cli.command()\ndef count(kind, twice):\n    {GET}\n"),
    ("typer", f"class A:\n    cli = typer.Typer()\n@A.cli.command()\ndef count(kind, twice):\n    {GET}\n"),
    ("typer", f"cli = typer.Typer()\ndef count(kind, twice):\n    {GET}\ncli.command()(count)\n"),
    # One that is given to the library, which runs it at once or when it is called.
    ("typer", f"def count(kind, twice):\n    {GET}\n{BLOCK}typer.run(count)\n"),
    ("typer", f"from typer import run\ndef count(kind, twice):\n    {GET}\ndef start():\n    run(function=count)\n"),
    ("click", f"def count(kind, twice):\n    {GET}\n{BLOCK}click.Command('n', callback=count)()\n"),
    ("click", f"def count(kind, twice):\n    {GET}\ncli = click.Command('n', None, count)\n"),
    ("click", f"def count(kind, twice):\n    {GET}\ncli = click.Group('n', callback=count)\n"),
    ("typer", f"def count(kind, twice):\n    {GET}\ncli = typer.Typer(callback=count)\n"),
]


@pytest.mark.parametrize(("library", "source"), COMMANDS)
def test_a_command(tmp_path: Path, library: str, source: str) -> None:
    """Neither library awaits a command: it would do nothing, and say that all went well."""
    base = "import typer\ncli = typer.Typer()\n"
    result = convert_(tmp_path / "first", source, base=base)
    [entry] = result.entries
    assert (entry.code, entry.severity, line_of(entry, source).startswith("def count(")) == ("CV022", "edit", True)
    assert entry.message == (
        f"`app.m.count` becomes a coroutine, and {library}, which calls it as a command, does not await it"
    )
    assert entry.fix == (
        f"{MAKE}move the code to an `async def _count(kind, twice)`, and leave `runner.run(_count, kind, twice)` in "
        f"the plain `def count` that {library} calls"
    )
    source = result.files["src/app/m.py"].removeprefix(IMPORTS)
    [again] = convert_(tmp_path / "again", source, base=base).entries
    assert (again.code, again.severity, again.line, again.fix) == ("CV022", "edit", entry.line, entry.fix)
    assert again.message == entry.message.replace("becomes", "is")


def test_a_command_that_takes_any_options(tmp_path: Path) -> None:
    """The coroutine function takes them as the command does."""
    source = f"@click.command()\ndef count(kind, *words, **options):\n    {GET}\n"
    [entry] = convert_(tmp_path, source).entries
    assert entry.fix == (
        f"{MAKE}move the code to an `async def _count(kind, *words, **options)`, and leave "
        "`runner.run(_count, kind, *words, **options)` in the plain `def count` that click calls"
    )


@pytest.mark.parametrize(
    "source",
    [
        # What was corrected as the entries say.
        (
            f"{RUNNER}def count(**options):\n    runner.run(_count, **options)\n"
            f"async def _count(**options):\n    await {GET}\n{BLOCK}typer.run(count)\n"
        ),
        (
            f"{RUNNER}cli = typer.Typer()\n@cli.command()\ndef count(kind: str):\n    runner.run(_count, kind)\n"
            f"async def _count(kind: str):\n    await {GET}\n"
        ),
        f"{RUNNER}async def main():\n    await {GET}\n{BLOCK}runner.script(main)\n",
        f"{RUNNER}async def load(name):\n    await {GET}\n{BLOCK}runner.run(load, sys.argv[1])\n",
        f"{RUNNER}async def main():\n    await {GET}\ndef script():\n    return runner.run(main)\n",
        # A command that needs no event loop.
        "cli = typer.Typer()\n@cli.command()\ndef count(kind: str):\n    print(kind)\n",
        f"def count(kind: str):\n    print(kind)\n{BLOCK}typer.run(count)\n",
    ],
)
def test_scripts_that_are_right(tmp_path: Path, source: str) -> None:
    """The advice ends in code that has no entry, and that a conversion leaves alone."""
    settings = '[project.scripts]\nrun = "app.m:script"\n'
    result = convert_(tmp_path, source, settings, config="class Settings: ...\n")
    assert (result.entries, result.result.sources) == ([], {})


@pytest.mark.parametrize("is_set", [True, False])
def test_other_code_that_starts_by_itself(tmp_path: Path, *, is_set: bool) -> None:
    """Its entry names the runner of the setting as well, when there is one."""
    settings = '[tool.kwik-migrate]\nkeep_sync = ["app.m:work"]\n'
    source = f"def load():\n    return {GET}\ndef work():\n    load()\n"
    result = convert_(tmp_path, source, settings + ('runner = "app.jobs:own"\n' if is_set else ""))
    [entry] = result.entries
    own = "`own.run(load, 1)`, with `own` of `app.jobs`" if is_set else "`runner.run(load, 1)`"
    way = "`own.run`" if is_set else "`AsyncRunner.run` of `kwik.runner`"
    fix = f"run the coroutine function with {way}, as in {own}, or keep a sync version of what it needs"
    assert (entry.code, entry.fix) == ("CV022", fix)


def test_another_decorator_of_that_name(tmp_path: Path) -> None:
    """It may await the function: that is asked for as with any other decorator that is not known."""
    result = convert_(tmp_path, f"@other.command()\nasync def count(kind: str):\n    await {GET}\n")
    [entry] = result.entries
    assert (entry.code, findings.UNDER_DECORATOR in entry.message, result.result.sources) == ("CV011", True, {})


# -- what runs in an event loop of its own ---------------------------------------------------------------------


SLOW = f"def slow():\n    time.sleep(1)\nasync def work():\n    await {GET}\n    slow()\n"
ROUTE = "from fastapi import APIRouter\nrouter = APIRouter()\n@router.get('/')\nasync def route():\n    await work()\n"
STARTS = [
    f"import asyncio\n{BLOCK}asyncio.run(work())\n",
    "import asyncio\ndef main():\n    asyncio.run(work())\n",
    f"{RUNNER}{BLOCK}runner.script(work)\n",
    f"{RUNNER}{BLOCK}runner.run(work)\n",
    f"{RUNNER}cli = typer.Typer()\n@cli.command()\ndef start():\n    runner.run(work)\n",
    f"{RUNNER}def begin():\n    runner.run(work)\n{BLOCK}typer.run(begin)\n",
    # Before the first conversion.
    f"async def main():\n    await work()\n{BLOCK}main()\n",
    "async def start():\n    await work()\n",
    "@click.command()\nasync def begin():\n    await work()\n",
    f"async def begin():\n    await work()\n{BLOCK}typer.run(begin)\n",
    f"async def begin():\n    await work()\ndef main():\n    typer.run(begin)\n{BLOCK}main()\n",
]


@pytest.mark.parametrize("start", STARTS)
def test_what_only_a_script_runs(tmp_path: Path, start: str) -> None:
    """Its event loop has nothing else to go on with, as that of a task: what blocks there is right."""
    settings = '[project.scripts]\nrun = "app.m:start"\n'
    config = "class Settings: ...\n"
    alone = convert_(tmp_path / "alone", f"{SLOW}{start}", settings, config=config)
    assert "CV070" not in alone.codes
    shared = convert_(tmp_path / "shared", f"{SLOW}{start}{ROUTE}", settings, config=config)
    assert "CV070" in shared.codes


@pytest.mark.parametrize(
    "start",
    [
        "def later():\n    return work\n",
        "TABLE = {'x': work}\n",
        "async def nobody_calls():\n    await work()\n",
        "import asyncio\nasync def other():\n    asyncio.create_task(work())\n",
        # What a script gives away may run anywhere, and so may what an import of the module leads to.
        f"def main():\n    other.add_job(work)\n    other.serve()\n{BLOCK}main()\n",
        "def make():\n    async def later():\n        await work()\n    return later\nother.on(make())\n",
        # The conversion awaits it in the place of ``asyncio.run``.
        (
            "import asyncio\nfrom fastapi import APIRouter\nfrom sqlalchemy.orm import Session\nrouter = APIRouter()\n"
            "async def outer(session: Session):\n    inner(session)\ndef inner(session: Session):\n"
            "    session.commit()\n    asyncio.run(work())\n"
        ),
        # A script whose event loop has more than one thing to go on with.
        "import asyncio\nasync def main():\n    await asyncio.gather(work(), work())\nasyncio.run(main())\n",
        (
            "import asyncio\nasync def main():\n    async with asyncio.TaskGroup() as group:\n"
            "        group.create_task(work())\nasyncio.run(main())\n"
        ),
        "import asyncio\nasync def main():\n    await work()\n    await other.serve()\nasyncio.run(main())\n",
    ],
)
def test_what_may_run_beside_other_code(tmp_path: Path, start: str) -> None:
    """Nothing says that it is a script."""
    assert "CV070" in convert_(tmp_path, f"{SLOW}{start}").codes


LISTENS = "from sqlalchemy import event\nfrom sqlalchemy.orm import Session\ndef on(*_):\n    time.sleep(1)\n"
ADDS = [
    "event.listen(session, 'before_flush', on)",
    "event.listen(session, 'before_flush', lambda *_: time.sleep(1))",
    "event.listen(session, 'before_flush', time.sleep)",
    "@event.listens_for(session, 'before_flush')\n    def on_flush(*_):\n        time.sleep(1)",
]


@pytest.mark.parametrize("adds", ADDS)
@pytest.mark.parametrize("starts", ["@celery.shared_task\n", "@click.command()\n"])
def test_a_handler_of_a_task_or_a_script(tmp_path: Path, adds: str, starts: str) -> None:
    """It blocks what has nothing else to run, like any other call there; one of a route blocks all requests."""
    function = f"def add(session: Session):\n    {adds}\n    time.sleep(2)\n"
    source = f"import celery\n{LISTENS}{function}{starts}def start():\n    add(Session(other))\n"
    assert {"CV070", "CV071"}.isdisjoint(convert_(tmp_path / "alone", source).codes)
    route = "from fastapi import APIRouter\nrouter = APIRouter()\n@router.get('/')\ndef route(session: Session):\n"
    source = f"{LISTENS}{function}{route}    session.commit()\n    add(session)\n"
    assert {"CV070", "CV071"} <= {*convert_(tmp_path / "route", source).codes}


def test_a_handler_of_every_session(tmp_path: Path) -> None:
    """One that a module adds is there for all that import it."""
    source = f"{LISTENS.replace('def on', '@event.listens_for(Session, "before_flush")\ndef on')}"
    assert convert_(tmp_path, source).codes == ["CV071"]


def test_what_only_a_test_starts(tmp_path: Path) -> None:
    """A test shows nothing of what runs the function in the application."""
    test = "import asyncio\nfrom app.m import work\ndef test_work():\n    asyncio.run(work())\nasyncio.run(work())\n"
    files = {"pyproject.toml": "", "src/app/m.py": IMPORTS + SLOW, "tests/test_m.py": test}
    assert "CV070" in convert_files(tmp_path, files).codes
