"""
Tests for programs with session factories in objects that are right as they are: none has an edit, in either run.

One half is code of kwik 1.x that stays sync as a whole, whatever its annotations say, the other half code of 2.0 with
async and sync factories side by side. A change of what counts as an async factory in an object is to be seen here.
"""

import re
from pathlib import Path

import pytest

from .snippets import Project, convert_files

ROUTER = "router = APIRouter()\n"
HEADER = (
    "import asyncio\nimport atexit\nimport logging\nimport threading\nimport sqlalchemy\nimport typer\n"
    "from collections.abc import Callable\nfrom concurrent.futures import ThreadPoolExecutor\n"
    "from dataclasses import dataclass\nfrom functools import partial\nfrom fastapi import APIRouter, BackgroundTasks\n"
    "from kwik.crud import Context\nfrom kwik.database import (\n"
    "    create_async_engine, create_async_session_factory, create_engine, create_session, create_session_factory\n)\n"
    "from sqlalchemy import Engine\nfrom sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker\n"
    "from sqlalchemy.orm import Session, sessionmaker\nfrom vendor import made, settings\n"
    f"{ROUTER}pool = ThreadPoolExecutor(2)\ncli = typer.Typer()\n"
    "def safely(fn, *args):\n    try:\n        fn(*args)\n    except ValueError:\n        logging.exception('failed')\n"
)


def edits_of(tmp_path: Path, source: str) -> tuple[Project, list[str]]:
    """Convert a module twice, and return the project with the messages of the edits of both runs."""
    files = {"pyproject.toml": "", "src/app/m.py": source}
    first = convert_files(tmp_path / "first", files)
    again = convert_files(tmp_path / "again", files | first.files)
    return first, [entry.message for entry in (*first.entries, *again.entries) if entry.severity == "edit"]


def method(name: str, enter: str) -> str:
    """Return a method that uses the session which ``with`` enters."""
    return (
        f"    def {name}(self, code):\n        with {enter} as s:\n            s.scalar(code)\n            s.commit()\n"
    )


def reports(annotation: str = ": sessionmaker", enter: str = "self.make()") -> str:
    """Return a service that makes its sessions with the factory, or on the engine, that it is given."""
    given = f"    def __init__(self, make{annotation}):\n        self.make = make\n"
    return f"class Reports:\n{given}{method('build', enter)}"


# -- code that stays sync --------------------------------------------------------------------------------------

LOCAL = "engine = create_engine(settings)\nLocal = create_session_factory(engine)\n"
INJECTED = "@router.get('/')\ndef route(session: Session, ctx: Context):\n    return session.scalar(1)\n"
"""It uses the session of the request, and no factory of the module."""
REPORTS = f"{reports()}reports = Reports(Local)\n"
DATACLASS = f"@dataclass\nclass Reports:\n    make: sessionmaker\n{method('build', 'self.make()')}"
DAILY = f"{reports()}class Daily(Reports):\n    def run(self):\n        self.build(1)\n"
SERVICE = (
    f"{reports()}class Service:\n    def __init__(self, reports: Reports):\n        self.reports = reports\n"
    "    def run(self, code):\n        self.reports.build(code)\nservice = Service(Reports(Local))\n"
)
BOOKS = (
    "class Books:\n    def __init__(self, session: Session):\n        self.session = session\n"
    "    def add(self, code):\n        self.session.scalar(code)\n"
    f"{REPORTS.replace('s.scalar(code)', 'Books(s).add(code)')}"
)
DATABASE = (
    "class Database:\n    def __init__(self, make: sessionmaker[Session]):\n        self.make = make\n"
    "    def session(self) -> Session:\n        return self.make()\n"
    "class Repo:\n    def __init__(self, open_: Callable[[], Session]):\n        self.open = open_\n"
    f"{method('add', 'self.open()')}db = Database(Local)\n"
)
UNIT = (
    "class Unit:\n    def __init__(self, make{}):\n        self.make = make\n    def __enter__(self):\n"
    "        self.session = self.make()\n        return self\n    def __exit__(self, *_):\n"
    "        self.session.close()\ndef handle(unit, code):\n    with unit:\n        unit.session.scalar(code)\n"
)
OPEN = "    def open(self) -> Session:\n        return self.make()\n"
OPENS = f"{reports(': sessionmaker[Session]', 'self.open()')}{OPEN}reports = Reports(Local)\n"
WORKER = (
    "class Worker(threading.Thread):\n    def __init__(self, make: sessionmaker):\n        super().__init__()\n"
    f"        self.make = make\n{method('run', 'self.make()').replace('code)', 'code=1)', 1)}"
)
COMMAND = f"{reports()}@cli.command()\ndef nightly(code: int):\n    Reports(Local).build(code)\n"
STAYS_SYNC = {
    "a typed factory": (REPORTS, "reports.build(1)"),
    "beside a route": (f"{INJECTED}{REPORTS}", "reports.build(1)"),
    "of sessions": (f"{reports(': sessionmaker[Session]')}reports = Reports(Local)\n", "reports.build(1)"),
    "a callable": (f"{reports(': Callable[[], Session]')}reports = Reports(Local)\n", "reports.build(1)"),
    "no type": (f"{reports('')}reports = Reports(Local)\n", "reports.build(1)"),
    "an engine": (f"{reports(': Engine', 'create_session(self.make)')}reports = Reports(engine)\n", "reports.build(1)"),
    "a default": (f"{reports(': sessionmaker = Local')}reports = Reports()\n", "reports.build(1)"),
    "to a function": (f"{reports()}def run(reports: Reports):\n    reports.build(1)\n", "run(Reports(Local))"),
    "from a function": (f"{reports()}def new() -> Reports:\n    return Reports(Local)\n", "new().build(1)"),
    "a subclass": (DAILY, "Daily(Local).run()"),
    "a subclass of the module": (f"{DAILY}daily = Daily(Local)\n", "daily.run()"),
    "a dataclass": (f"{DATACLASS}reports = Reports(Local)\n", "reports.build(1)"),
    "in another object": (SERVICE, "service.run(1)"),
    "in a list": (f"{reports()}SERVICES = [Reports(Local)]\n", "for one in SERVICES:\n        one.build(1)"),
    "in a table": (f"{reports()}JOBS = {{'a': Reports(Local).build}}\n", "JOBS['a'](1)"),
    "a wrapper": (REPORTS, "safely(reports.build, 1)"),
    "a wrapper, in another object": (SERVICE, "safely(service.run, 1)"),
    "a partial": (REPORTS, "partial(reports.build, 1)()"),
    "map": (REPORTS, "list(map(reports.build, [1, 2]))"),
    "a pool": (REPORTS, "list(pool.map(reports.build, [1, 2]))"),
    "a thread": (REPORTS, "threading.Thread(target=reports.build, args=(1,)).start()"),
    "a timer": (REPORTS, "threading.Timer(3, reports.build, args=(1,)).start()"),
    "an executor": (REPORTS, "pool.submit(reports.build, 1)"),
    "an executor with a wrapper": (f"{INJECTED}{REPORTS}", "pool.submit(safely, reports.build, 1)"),
    "atexit": (REPORTS, "atexit.register(reports.build, 1)"),
    "a worker": (WORKER, "Worker(Local).start()"),
    "a command line": (COMMAND, "cli()"),
    "a repository": (BOOKS, "reports.build(1)"),
    "a unit of work": (UNIT.format(": sessionmaker"), "handle(Unit(Local), 1)"),
    "a unit of work, no type": (UNIT.format(""), "handle(Unit(Local), 1)"),
    "a method that opens": (DATABASE, "Repo(db.session).add(1)"),
    "a method that opens, entered": (DATABASE, "with db.session() as s:\n        s.scalar(1)"),
    "a method of its own that opens": (OPENS, "reports.build(1)"),
    "a method of its own that opens, with a wrapper": (OPENS, "safely(reports.build, 1)"),
    "of a library": (f"{reports()}reports = Reports(made(1))\n", "reports.build(1)"),
}


@pytest.mark.parametrize(("before", "body"), STAYS_SYNC.values(), ids=STAYS_SYNC)
def test_code_that_stays_sync_as_a_whole(tmp_path: Path, before: str, body: str) -> None:
    """Nothing makes its factory async, whatever an annotation or a thread may say."""
    source = f"{HEADER}{LOCAL}{before}def main():\n    {body}\nif __name__ == '__main__':\n    main()\n"
    project, edits = edits_of(tmp_path, source)
    assert (edits, "async def" in project.files["src/app/m.py"]) == ([], INJECTED in before)


@pytest.mark.parametrize("body", ["safely(reports.build, 1)", "pool.submit(safely, reports.build, 1)"])
def test_a_factory_that_only_a_thread_uses(tmp_path: Path, body: str) -> None:
    """A route with the session of the request gives the work away: it does not make the factory of that async."""
    source = f"{HEADER}{LOCAL}{REPORTS}{INJECTED}@router.get('/go')\ndef go(session: Session):\n    session.scalar(1)\n"
    assert edits_of(tmp_path, f"{source}    {body}\n")[1] == []


# -- code of kwik 2.0 ------------------------------------------------------------------------------------------

FACTORIES = (
    "engine = create_async_engine(settings)\nLocal = create_async_session_factory(engine)\n"
    "Plain = create_session_factory(create_engine(settings))\nOther = sessionmaker(sqlalchemy.create_engine('x'))\n"
    "@router.get('/used')\nasync def used():\n    async with Local() as s:\n        return await s.scalar(1)\n"
)
GO = "@router.get('/')\nasync def go(tasks: BackgroundTasks):\n    "
MADE = "reports = Reports(Local, Plain)\n"


def with_both(methods: str, *, is_typed: bool = True, name: str = "Reports") -> str:
    """Return a service with an async and a sync factory, of which ``methods`` use the one or the other."""
    given = "make: async_sessionmaker[AsyncSession], sync: sessionmaker[Session]" if is_typed else "make, sync"
    return (
        f"class {name}:\n    def __init__(self, {given}):\n        self.make, self.sync = make, sync\n"
        "    async def load(self):\n        async with self.make() as s:\n            return await s.scalar(1)\n"
        f"{methods}"
    )


WRITE = method("write", "self.sync()")
BUILD = "    def build(self, code):\n        self.write(code)\n"
OPENED = f"    @property\n    def opened(self):\n        return self.sync()\n{method('build', 'self.opened')}"
START = "    def start(self):\n        pool.submit(safely, self.write, 1)\n"
PURGE = "def purge(s: Session):\n    s.scalar(1)\n    s.commit()\n"
PURGES = "    def build(self, code):\n        with self.sync() as s:\n            purge(s)\n"
OF_CLASS = "@dataclass\nclass Reports:\n    make: async_sessionmaker[AsyncSession]\n    sync: sessionmaker[Session]\n"
NESTED = (
    f"{with_both(WRITE, name='Store')}class Reports:\n    def __init__(self, store: Store):\n"
    "        self.store = store\n    def build(self, code):\n        self.store.write(code)\n"
    "reports = Reports(Store(Local, Plain))\n"
)
BOTH, SUBMIT = f"{with_both(WRITE + BUILD)}{MADE}", "pool.submit(safely, reports.build, 1)"
RIGHT = {
    "an executor": (BOTH, SUBMIT),
    "an executor, no type": (f"{with_both(WRITE + BUILD, is_typed=False)}{MADE}", SUBMIT),
    "a factory of SQLAlchemy": (BOTH.replace("Plain", "Other"), SUBMIT),
    "a thread": (BOTH, "threading.Thread(target=safely, args=(reports.build, 1)).start()"),
    "an event loop": (BOTH, "await asyncio.get_running_loop().run_in_executor(None, safely, reports.build, 1)"),
    "to_thread": (BOTH, "await asyncio.to_thread(safely, reports.build, 1)"),
    "background tasks": (BOTH, "tasks.add_task(safely, reports.build, 1)"),
    "made in its place": (with_both(WRITE + BUILD), "pool.submit(safely, Reports(Local, Plain).build, 1)"),
    "in the method itself": (f"{with_both(method('build', 'self.sync()'))}{MADE}", SUBMIT),
    "for a function": (f"{PURGE}{with_both(PURGES)}{MADE}", SUBMIT),
    "a property": (f"{with_both(OPENED)}{MADE}", SUBMIT),
    "inherited": (f"{with_both(WRITE, name='Base')}class Reports(Base):\n{BUILD}{MADE}", SUBMIT),
    "in another object": (NESTED, SUBMIT),
    "a dataclass": (f"{OF_CLASS}{WRITE}{BUILD}{MADE}", SUBMIT),
    "a dataclass, a factory of SQLAlchemy": (f"{OF_CLASS}{WRITE}{BUILD}{MADE}".replace("Plain", "Other"), SUBMIT),
    "from the object itself": (f"{with_both(WRITE + START)}{MADE}", "reports.start()"),
    "a sync one alone": (f"{reports()}reports = Reports(Plain)\n", SUBMIT),
    "a sync one alone, called": (f"{reports()}reports = Reports(Plain)\n", "safely(reports.build, 1)"),
    "a worker": (WORKER, "Worker(Plain).start()"),
    "a method that opens": (DATABASE.replace("Local", "Plain"), "pool.submit(safely, Repo(db.session).add, 1)"),
    "a method of its own that opens": (OPENS.replace("Local", "Plain"), "safely(reports.build, 1)"),
    "a method of its own that opens, to_thread": (
        OPENS.replace("Local", "Plain"),
        "await asyncio.to_thread(safely, reports.build, 1)",
    ),
}


@pytest.mark.parametrize(("before", "body"), RIGHT.values(), ids=RIGHT)
def test_code_with_an_async_and_a_sync_factory(tmp_path: Path, before: str, body: str) -> None:
    """Only the factory that a method has a name of counts: what works with the sync one stays as it is."""
    source = f"{HEADER}{FACTORIES}{before}{GO}{body}\n"
    project, edits = edits_of(tmp_path, source)
    # The annotation of a parameter may change, which matters to no program that runs.
    texts = [re.sub(r"def __init__.*", "", text) for text in (project.files["src/app/m.py"], source)]
    assert (texts[0].partition(ROUTER)[2], edits) == (texts[1].partition(ROUTER)[2], [])


OF_ASYNC = {
    "itself": f"{WRITE}{method('build', 'self.make()')}",
    "through another method": f"{WRITE}{method('store', 'self.make()')}{BUILD.replace('write', 'store')}",
    "through a property": f"{WRITE}{OPENED.replace('self.sync()', 'self.make()')}",
    "through a function": f"{WRITE}    def build(self, code):\n        store(self, code)\n",
}


@pytest.mark.parametrize("own", ["Plain", "Other"])
@pytest.mark.parametrize("methods", OF_ASYNC.values(), ids=OF_ASYNC)
def test_a_method_that_uses_the_async_one_of_two_factories(tmp_path: Path, methods: str, own: str) -> None:
    """Whatever else its object has, it cannot work: it has an edit in both runs, or what it calls does."""
    store = "def store(them, code):\n    with them.make() as s:\n        s.scalar(code)\n"
    before = f"{store}{with_both(methods, is_typed=False)}{MADE.replace('Plain', own)}"
    _, edits = edits_of(tmp_path, f"{HEADER}{FACTORIES}{before}{GO}{SUBMIT}\n")
    assert len(edits) == len(("first", "again"))
    assert all(re.match(r"`app\.m\.(Reports\.)?(build|store)` ", one) for one in edits)


@pytest.mark.parametrize("own", ["Plain", "Other"])
@pytest.mark.parametrize("annotation", ["", ": sessionmaker"])
def test_a_method_with_the_async_factory_of_the_module(tmp_path: Path, annotation: str, own: str) -> None:
    """The object takes it itself, and what it is given stays sync: only the method with the async one has an edit."""
    given = f"    def __init__(self, sync{annotation}):\n        self.sync = sync\n        self.make = Local\n"
    before = f"class Reports:\n{given}{WRITE}{method('build', 'self.make()')}reports = Reports({own})\n"
    body = "safely(reports.build, 1)\n    safely(reports.write, 1)\n"
    _, edits = edits_of(tmp_path, f"{HEADER}{FACTORIES}{before}{GO}{body}")
    assert [one.partition(" ")[0] for one in edits] == ["`app.m.Reports.build`"] * len(("first", "again"))


# -- code that is converted without a rest ---------------------------------------------------------------------

ADD = "def add(open_: Callable[[], Session], code):\n    with open_() as s:\n        s.scalar(code)\n"
BY_VARIABLE = "s = self.make()\n        return s"
BY_METHOD = "return self.new()\n    def new(self) -> Session:\n        return self.make()\n"
OPENERS = {
    "to a repository": (DATABASE, "Repo(db.session).add(1)"),
    "to a function": (f"{DATABASE}{ADD}", "add(db.session, 1)"),
    "a variable": (DATABASE.replace("return self.make()", BY_VARIABLE), "Repo(db.session).add(1)"),
    "of another method": (DATABASE.replace("return self.make()\n", BY_METHOD), "Repo(db.session).add(1)"),
    "one of two": (DATABASE.replace("return self.make()", "return made(1) or self.make()"), "Repo(db.session).add(1)"),
}


@pytest.mark.parametrize(("before", "body"), OPENERS.values(), ids=OPENERS)
def test_a_method_that_only_gives_a_session_back(tmp_path: Path, before: str, body: str) -> None:
    """It has nothing to await, and as a coroutine function it would break what enters the session."""
    used = "@router.get('/')\ndef go():\n    with Local() as s:\n        s.scalar(1)\n    "
    project, edits = edits_of(tmp_path, f"{HEADER}{LOCAL}{before}{used}{body}\n")
    source = project.files["src/app/m.py"]
    assert "    def session(self) -> AsyncSession:\n" in source
    assert re.search(r"async with (self\.open|open_)\(\) as s:\n +await s\.scalar", source)
    assert edits == []


BY_BASE = OPENS.replace("class Reports:", f"class Base:\n{OPEN}class Reports(Base):").replace(
    f"{OPEN}reports", "reports"
)
OF_DATABASE = (
    f"{DATABASE.partition('class Repo')[0]}{reports(': Database', 'self.make.session()')}"
    "reports = Reports(Database(Local))\n"
)
GIVES_BACK = {
    "a method": (OPENS, "Reports.open"),
    "no type": (OPENS.replace(" -> Session", ""), "Reports.open"),
    "a property": (
        OPENS.replace("    def open", "    @property\n    def open").replace("self.open()", "self.open"),
        "Reports.open",
    ),
    "a base class": (BY_BASE, "Base.open"),
    "another object": (OF_DATABASE, "Database.session"),
    "a variable": (OPENS.replace("return self.make()", BY_VARIABLE), "Reports.open"),
    "of another method": (OPENS.replace("return self.make()\n", BY_METHOD), "Reports.new"),
}


@pytest.mark.parametrize(
    "body",
    [
        "safely(reports.build, 1)",
        "await asyncio.to_thread(safely, reports.build, 1)",
        "BackgroundTasks().add_task(safely, reports.build, 1)",
    ],
)
@pytest.mark.parametrize(("before", "opener"), GIVES_BACK.values(), ids=GIVES_BACK)
def test_a_method_that_gives_a_session_back_to_code_that_stays_sync(
    tmp_path: Path, before: str, opener: str, body: str
) -> None:
    """What gets the session cannot enter it, and the method has the only edit that says so, in both runs."""
    used = "@router.get('/')\nasync def go():\n    with Local() as s:\n        s.scalar(1)\n    "
    _, edits = edits_of(tmp_path, f"{HEADER}{LOCAL}{before}{used}{body}\n")
    assert [one.partition(" ")[0] for one in edits] == [f"`app.m.{opener}`"] * len(("first", "again"))


USES = {
    "a statement": "self.make().scalar(code)",
    "a variable": "s = self.make()\n        s.commit()\n        return s",
    "an attribute": "self.session = self.make()",
    "to a function": "purge(self.make())",
}


@pytest.mark.parametrize("body", USES.values(), ids=USES)
def test_a_method_that_does_more_with_a_session(tmp_path: Path, body: str) -> None:
    """Something has to await, there or in what reads the attribute: the method keeps its edit in both runs."""
    given = "    def __init__(self, make: sessionmaker):\n        self.make = make\n"
    before = f"{PURGE}class Reports:\n{given}    def build(self, code):\n        {body}\nreports = Reports(Local)\n"
    used = "@router.get('/')\ndef go():\n    with Local() as s:\n        s.scalar(1)\n    safely(reports.build, 1)\n"
    _, edits = edits_of(tmp_path, f"{HEADER}{LOCAL}{before}{used}")
    assert [one.partition(" ")[0] for one in edits] == ["`app.m.Reports.build`"] * len(("first", "again"))
