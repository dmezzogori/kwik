"""Tests for a project that is converted again: what is still wrong has an entry, and what is right has none."""

import re
from dataclasses import dataclass
from pathlib import Path
from textwrap import indent

import pytest
from kwik_migrate.convert import findings, roots
from kwik_migrate.convert.config import Config
from kwik_migrate.convert.manifest import Manifest
from kwik_migrate.convert.pipeline import ConvertResult, convert
from kwik_migrate.convert.scripts import NEW_RUNNER, RUN_IT

from .conftest import analyse_, write_files
from .snippets import HEADER

LOAD = "def load(n):\n    return crud_users.get(entity_id=n, context=None)\n"
A_LOAD = "async def load(n):\n    return await crud_users.get(entity_id=n, context=None)\n"
ROUTE = "@router.get('/')\ndef route(kind):\n    "
A_ROUTE = "@router.get('/')\nasync def route(kind):\n    "
RETRY = "def retry(function, *args):\n    return function(*args)\n"
BUS = "class Bus:\n    def __init__(self, function):\n        self.function = function\n"
A_ENGINE = "from kwik.database import create_async_engine, create_async_session\nengine = create_async_engine('x')\n"
ENGINE = f"engine = create_engine('x')\n{ROUTE}with create_session(engine) as s:\n        s.execute(1)\n"
CONVERTED = f"{A_ENGINE}{A_ROUTE}async with create_async_session(engine) as s:\n        await s.execute(1)\n"
AN_ENGINE = "own = create_engine('y')\n"
ANNOUNCED = re.compile(r"# (\S+) (\S+)$")


def run(root: Path) -> tuple[ConvertResult, list[tuple[str, int, str]]]:
    """Convert the project at ``root`` in place, and return the file, line, code and severity of each entry as well."""
    result = convert(root, Config.load(root), Manifest.load())
    for path, source in result.sources.items():
        path.write_text(source, encoding="utf-8")
    return result, [(entry.path.stem, entry.line, entry.code + entry.severity[0]) for entry in result.entries]


def announced(files: dict[str, str], number: int) -> list[tuple[str, int, str]]:
    """Return what the comments in ``files`` say of a run, the first or the second one."""
    return [
        (Path(name).stem, line, match[number])
        for name, source in sorted(files.items())
        for line, text in enumerate(source.splitlines(), start=1)
        if (match := ANNOUNCED.search(text)) and match[number] != "-"
    ]


@dataclass(frozen=True)
class Left:
    """
    Code of which a conversion leaves something to do by hand.

    A comment ``# CV022e CV011r`` has the code of the entry of its line in the first run and in the second one, with the
    first letter of the severity, or ``-`` for none. ``right`` is what somebody makes of the module, with functions of
    it in ``async_roots``. ``test`` is a module of tests, which stays as it is.
    """

    source: str
    right: str = ""
    roots: str = ""
    test: str = ""


GIVEN = [
    Left(
        f"{LOAD}def retry(function, *args):\n    found = function(*args)\n    return found or None\n"
        f"{ROUTE}return retry(load, 1)  # CV022e CV022e\n",
        f"{A_LOAD}async def retry(function, *args):\n    found = await function(*args)\n    return found or None\n"
        f"{A_ROUTE}return await retry(load, 1)\n",
    ),
    # What gives back the coroutine is right once its caller awaits that.
    Left(
        f"{LOAD}{RETRY}{ROUTE}return retry(load, 1)  # CV022e CV022e\n",
        f"{A_LOAD}{RETRY}{A_ROUTE}return await retry(load, 1)\n",
    ),
    Left(
        f"{LOAD}{RETRY}def twice(function):\n    return retry(function, 1), 2\n{ROUTE}twice(load)  # CV022e CV022e\n",
        f"{A_LOAD}{RETRY}def once(function):\n    return retry(function, 1)\n"
        f"{A_ROUTE}job = once(load)\n    await asyncio.gather(job, retry(load, 2))\n",
    ),
    Left(
        f"{LOAD}def log(function):\n    try:\n        return function(1)\n    except ValueError:\n        return None\n"
        f"async def main():\n    log(load)  # CV022e CV022e\n",
        f"{A_LOAD}async def log(function):\n    try:\n        return await function(1)\n    except ValueError:\n"
        "        return None\nasync def main():\n    await log(load)\n",
    ),
    Left(
        f"{LOAD}async def offload(function):\n    return await asyncio.to_thread(function, 1)\n"
        "async def main():\n    await offload(load)  # CV022e CV022e\n",
        f"{A_LOAD}async def offload(function):\n    return await function(1)\n"
        "async def main():\n    await offload(load)\n",
    ),
    # The first run asks to check it, and nothing shows whether somebody did.
    Left(f"{LOAD}def keep(function):\n    made(function)\n{ROUTE}keep(load)  # CV011r -\n"),
]
TWO = LOAD + LOAD.replace("load", "size")
TABLES = [
    Left(
        f"{LOAD}HANDLERS = {{'a': load}}  # CV022e CV022e\n{ROUTE}return HANDLERS[kind](1)\n",
        f"{A_LOAD}HANDLERS = {{'a': load}}\n{A_ROUTE}return await HANDLERS[kind](1)\n",
    ),
    Left(
        f"{LOAD}JOBS = [load]  # CV022e CV022e\n{ROUTE}for job in JOBS:\n        job(1)\n",
        f"{A_LOAD}JOBS = [load]\n{A_ROUTE}await asyncio.gather(*(job(1) for job in JOBS))\n",
    ),
    Left(
        f"{LOAD}HANDLERS = {{'a': load}}  # CV022e CV022e\ndef pick(kind):\n    return HANDLERS[kind](1)\n"
        f"{ROUTE}return pick(kind)\n",
        f"{A_LOAD}HANDLERS = {{'a': load}}\ndef pick(kind):\n    return HANDLERS[kind](1)\n"
        f"{A_ROUTE}return await pick(kind)\n",
    ),
    # What it gives when it has no such item is called where the items are, so they have one entry together.
    *(
        Left(
            f"{LOAD}T = {{'a': made}}\n{ROUTE}if {code}:  # CV022e CV022e\n        return 1\n",
            f"{A_LOAD}T = {{'a': made}}\n{A_ROUTE}if await {code}:\n        return 1\n",
        )
        for code in ("T.get(kind, load)(1)", "T.pop(kind, load)(1)", "{'b': made}.get(kind, load)(1)")
    ),
    Left(f"{LOAD}T = {{'a': made}}\n{ROUTE}work = T.get(kind, load)  # CV022e CV022e\n    return work(1)\n"),
    Left(f"{TWO}T = {{'a': size}}  # CV022e CV022e\n{ROUTE}return T.get(kind, load)(1)\n"),
    Left(f"{TWO}{ROUTE}return T.get(kind, load)(1)\nT = {{'a': size}}  # CV022e CV022e\n"),
    Left(f"{TWO}{ROUTE}return {{'a': size}}.get(kind, load)(1)  # CV022e CV022e\n"),
    # A framework awaits a route, and says nothing of what else gets its coroutine.
    Left(
        f"@router.get('/a')\n{LOAD}HANDLERS = {{'a': load}}  # CV022e CV011r\n{ROUTE}return made(HANDLERS[kind](1))\n",
    ),
    # Nothing in sight calls it: somebody has to say that it is awaited.
    Left(
        f"{LOAD}HANDLERS = {{'a': load}}  # CV022e CV011r\n", f"{A_LOAD}HANDLERS = {{'a': load}}\n", roots="app.m.load"
    ),
    # Nor does it where a test only looks for one, or where the class is one of a library, which may read its table.
    *(
        Left(
            f"{TWO}{table}  # CV022e CV011r\n",
            test=f"from app.m import *\nALL = (load, size)\ndef test_it():\n    assert {test} and size in ALL\n",
        )
        for table, test in (
            ("HANDLERS = [load, size]", "load in HANDLERS"),
            ("HANDLERS = {'a': load, 'b': size}", "HANDLERS['a'] is load"),
            ("class Settings(made.Worker):\n    functions = [load, size]", "load in Settings.functions"),
        )
    ),
    Left(
        f"{TWO}class Settings(made.Worker):\n    functions = [load, size]  # CV022e CV011r\n"
        "    def has(self, one):\n        return one in self.functions\n"
    ),
]
MAKES = (
    "from dataclasses import dataclass\nfrom types import SimpleNamespace\nfrom unittest.mock import Mock\n"
    f"@dataclass\nclass Kept:\n    load: object\ndef make():\n{indent(LOAD, '    ')}"
)
A_MAKES = MAKES.replace("def load", "async def load").replace("return crud", "return await crud")
"""What begins to make an object with a function of its own; ``Kept`` has it as a field."""
OBJECTS = [
    Left(
        f"{LOAD}{ROUTE}return partial(load, 1)()  # CV022e CV022e\n",
        f"{A_LOAD}{A_ROUTE}return await partial(load, 1)()\n",
    ),
    Left(
        f"{LOAD}{BUS}    def fire(self):\n        return self.function(1)\n{ROUTE}Bus(load).fire()  # CV022e CV022e\n",
        f"{A_LOAD}{BUS}    def fire(self):\n        return self.function(1)\n{A_ROUTE}await Bus(load).fire()\n",
    ),
    Left(
        f"{LOAD}{BUS}    def fire(self):\n        self.function(1)\n{ROUTE}Bus(load).fire()  # CV022e CV022e\n",
        f"{A_LOAD}{BUS}    async def fire(self):\n        await self.function(1)\n{A_ROUTE}await Bus(load).fire()\n",
    ),
    # The place that gives an object a function has the first entry, and what calls it there has the second one.
    *(
        Left(
            f"{MAKES}    return {made}  # CV011r -\n{ROUTE}return make().load(1)  # - CV010r\n",
            f"{A_MAKES}    return {made}\n{A_ROUTE}return await make().load(1)\n",
        )
        for made in ("SimpleNamespace(load=load)", "Mock(id=1, load=load)", "SimpleNamespace(load=partial(load))")
    ),
    Left(  # the first entry names both calls
        f"{MAKES}    return SimpleNamespace(load=load)  # CV011r -\n{ROUTE}return make().load(1)  # - CV010r\n"
        "def other():\n    return make().load(2)  # - CV010r\n",
        f"{A_MAKES}    return SimpleNamespace(load=load)\n{A_ROUTE}return await make().load(1)\n"
        "async def other():\n    return await make().load(2)\n",
    ),
    Left(
        f"{MAKES}    return Kept(load)  # CV011r -\n"
        "@router.get('/')\ndef route(x=Depends(make)):\n    return x.load(1)  # - CV010r\n",
        f"{A_MAKES}    return Kept(load)\n"
        "@router.get('/')\nasync def route(x=Depends(make)):\n    return await x.load(1)\n",
    ),
    *(
        Left(
            f"{MAKES}    one = SimpleNamespace()\n    {put} = load  # CV022e -\n    return one\n"
            f"{ROUTE}x = make()\n    return x.load(1)  # CV010r CV010r\n",
            f"{A_MAKES}    one = SimpleNamespace()\n    {put} = load\n    return one\n"
            f"{A_ROUTE}x = make()\n    return await x.load(1)\n",
        )
        for put in ("one.load", "one.__dict__['load']", "vars(one)['load']")
    ),
]
NAMED = [
    Left(f"{LOAD}made().add_job(load)  # CV022e CV011r\n", f"{A_LOAD}made().add_job(load)\n", roots="app.m.load"),
    Left(
        f"@made.command()\n{LOAD.replace('(n):', '(n):  # CV022e CV011r')}",
        f"@made.command()\n{A_LOAD}",
        roots="app.m.load",
    ),
    # Kwik and others await what they are given, and what is awaited itself knows of coroutines.
    Left("", f"from kwik import Kwik\n{A_LOAD}app = Kwik(router, seed_db=load)\n"),
    Left("", f"{A_LOAD}def main():\n    anyio.run(load, 1)\n"),
    Left("", f"{A_LOAD}async def main(group):\n    group.start_soon(load, 1)\n"),
    Left("", f"{A_LOAD}async def main():\n    await made(load)\n"),
    # An async context manager is none that something has to await.
    Left(
        "",
        "from contextlib import asynccontextmanager\n@asynccontextmanager\nasync def scope():\n"
        "    await crud_users.get(entity_id=1, context=None)\n    yield\n",
    ),
    # An event loop that the conversion could not take out fails in what is a coroutine by then.
    Left(
        f"{LOAD}def work(ctx):\n    load(1)\n    asyncio.run(*ctx)  # CV022e CV022e\nasync def main():\n    work([])\n",
        f"{A_LOAD}async def work(ctx):\n    await load(1)\n    await ctx[0]\nasync def main():\n    await work([])\n",
    ),
    # What only had to be checked, since other code calls it as well.
    Left(f"{LOAD}async def main():\n    load(1)\n    made(load)  # CV011r -\n"),
    # The calls of a function that another one gives back have their own findings.
    Left(
        f"{LOAD}def make(n):\n    def inner():\n        return load(n)\n    return inner  # CV011r -\n"
        f"{ROUTE}return make(1)()  # CV022e CV010r\n",
        f"{A_LOAD}def make(n):\n    async def inner():\n        return await load(n)\n    return inner\n"
        f"{A_ROUTE}return await make(1)()\n",
    ),
    Left(
        f"{LOAD}from kwik.bridge import call_sync\ndef hook(done):\n    made(done)\n"
        "async def main(s):\n    await call_sync(s, hook, load)  # CV022e CV011r\n",
        f"{A_LOAD}from kwik.bridge import call_sync, wait\ndef hook(n):\n    wait(load(n))\n"
        "async def main(s):\n    await call_sync(s, hook, 1)\n",
    ),
]
OF_TESTS = [
    Left(
        "class Repo:\n    def go(self):\n        return crud_users.get(entity_id=1, context=None)\n",
        test=(
            "import unittest\nfrom app.m import Repo\nclass Fake(Repo, unittest.TestCase):\n"
            "    def go(self):  # CV054e CV054e\n        return 1\n"
        ),
    ),
    Left(LOAD, test="from app.m import load\ndef test_it(session):\n    session.run_sync(load)  # CV054e CV054e\n"),
    Left(
        f"def size(n):\n    return n\n{LOAD}",
        test=(
            "from app import m\ndef test_it(monkeypatch):\n    def spy(n):\n        return m.load(n)\n"
            "    monkeypatch.setattr(m, 'size', spy)  # CV022e CV011r\n"
        ),
    ),
    # The test shows by itself that nothing awaits these.
    Left(LOAD, test="from app import m\n@made.step()\ndef step():  # CV022e -\n    m.load(1)\n"),
    Left(
        LOAD,
        test=(
            "from app import m\ndef test_it(monkeypatch):\n    def spy(n):\n        return m.load(n)\n"
            "    monkeypatch.setattr(made, 'size', spy)  # CV022e -\n"
        ),
    ),
]
NEW = "def new():\n    return create_session(engine)\n"
ENGINES = [
    Left(
        f"{ENGINE}def script():\n    with Session(engine) as s:  # CV030e CV030e\n        s.execute(1)\n",
        f"{CONVERTED}def script():\n    with Session(engine.sync_engine) as s:\n        s.execute(1)\n",
    ),
    Left(
        f"{ENGINE}def script():\n    with create_session(engine) as s:  # CV022e CV022e\n        s.execute(1)\n",
        f"{AN_ENGINE}{CONVERTED}def script():\n    with create_session(own) as s:\n        s.execute(1)\n",
    ),
    Left(
        f"{ENGINE}def script():\n    with engine.connect() as c:  # CV022e CV022e\n        c.execute(1)\n",
        f"{CONVERTED}def script():\n    with engine.sync_engine.connect() as c:\n        c.execute(1)\n",
    ),
    Left(
        f"{ENGINE}def script():\n    engine.dispose()  # CV022e CV022e\n",
        f"{CONVERTED}def script():\n    asyncio.run(engine.dispose())\n",
    ),
    Left(
        f"{ENGINE}def script():\n    sqlalchemy.MetaData().create_all(engine)  # CV030e CV030e\n",
        f"{CONVERTED}def tables(c):\n    sqlalchemy.MetaData().create_all(c)\nasync def main():\n"
        "    async with engine.begin() as c:\n        await c.run_sync(tables)\n",
    ),
    # In code that awaits as well: only an engine of its own helps.
    Left(
        f"{ENGINE}@router.get('/')\ndef other():\n    with create_session(engine) as s:\n        s.execute(1)\n"
        "    sqlalchemy.MetaData().create_all(engine)  # CV030e CV030e\n",
        f"{CONVERTED}@router.get('/')\nasync def other():\n    async with engine.begin() as c:\n"
        "        await c.run_sync(lambda c: sqlalchemy.MetaData().create_all(c))\n",
    ),
    Left(
        f"from sqlalchemy.orm import sessionmaker\n{ENGINE}maker = sessionmaker(engine)  # CV030e CV030e\n",
        "from sqlalchemy.ext.asyncio import AsyncSession\nfrom sqlalchemy.orm import sessionmaker\n"
        f"{CONVERTED}maker = sessionmaker(engine, class_=AsyncSession)\n",
    ),
    Left(f"{ENGINE}def script():\n    made(Session(**{{'bind': engine}}))  # CV030e CV030e\n"),
    # An async session has no ``query``, wherever that is.
    Left(
        f"maker = create_session_factory(create_engine('x'))\n{ROUTE}return maker().scalar(1)\n"
        "maker().query(1)  # CV039e CV039e\n",
    ),
    # What a ``with`` gives there goes with its entry, but for what may be another object.
    Left(
        f"{ENGINE}class Tool:\n    def __init__(self):\n        with engine.connect() as c:  # CV030e CV030e\n"
        "            self.n = c.scalar(1)\n            c.execute(1)\n",
    ),
    *(
        Left(
            f"{ENGINE}class Tool:\n    def __init__(self, flag):\n        c = {first}\n        if flag:\n"
            "            with engine.connect() as c:  # CV030e CV030e\n                ...\n"
            "        c.execute(1)  # CV030e CV030e\n"
        )
        for first in ("engine.connect()  # CV030e CV030e", "eng.connect()")
    ),
    # One that a function without an annotation gives, and one of an attribute.
    Left(
        f"{ENGINE}def new():\n    return create_session(engine)\ndef script():\n"
        "    with new() as s:  # CV022e CV022e\n        s.execute(1)\n",
        f"{CONVERTED}def new():\n    return create_async_session(engine)\nasync def main():\n"
        "    async with new() as s:\n        await s.execute(1)\n",
    ),
    Left(
        f"{ENGINE}class Holder:\n    def __init__(self):\n        self.own = engine\n"
        "    def close(self):\n        self.own.dispose()  # CV022e CV022e\n",
    ),
    Left(
        f"{ENGINE}def new():\n    return create_session(engine)\ndef script():\n"
        "    s: Session = new()\n    s.execute(1)  # CV022e CV022e\n",
    ),
    # One of a function that another one is given and calls.
    *(
        Left(f"{ENGINE}{NEW}def once(make):\n    return make()\n{code}")
        for code in (
            "def script():\n    s = once(new)\n    s.execute(1)  # CV022e CV022e\n",
            "class Tool:\n    def __init__(self):\n        with once(new) as s:  # CV030e CV030e\n            ...\n",
        )
    ),
    # One that may be another one.
    Left(
        f"{ENGINE}def new():\n    return create_session(engine)\ndef script(old):\n"
        "    s = Session(eng) if old else new()\n    s.execute(1)  # CV022e CV022e\n",
    ),
    # What a function of the project makes of it, or does with it.
    Left(
        f"{ENGINE}def count(e):\n    s = create_session(e)  # CV022e CV022e\n    return s.scalar(1)\n"
        "def script():\n    return count(engine)  # CV022e CV022e\n"
    ),
    Left(f"{ENGINE}def loose(db):\n    db.dispose()  # CV022e CV022e\ndef script():\n    loose(engine)\n"),
]
GENERATORS = [
    Left(
        "def rows(session: Session = Depends(made)):\n    yield session.scalar(1)\n"
        "@router.get('/')\ndef route(n=Depends(rows)):\n    ...\n"
        "def script():\n    return list(rows(1))  # CV022e CV022e\n",
        "from sqlalchemy.ext.asyncio import AsyncSession\n"
        "async def rows(session: AsyncSession = Depends(made)):\n    yield await session.scalar(1)\n"
        "@router.get('/')\nasync def route(n=Depends(rows)):\n    ...\n"
        "async def script():\n    return [row async for row in rows(1)]\n",
    ),
    Left(
        "def rows(session: Session = Depends(made)):\n    yield session.scalar(1)\n"
        "@router.get('/')\ndef route(n=Depends(rows)):\n    ...\n"
        "def script():\n    found = rows(1)  # CV022e CV022e\n    for row in found:\n        made(row)\n",
        "from fastapi.responses import StreamingResponse\nfrom sqlalchemy.ext.asyncio import AsyncSession\n"
        "async def rows(session: AsyncSession):\n    yield await session.scalar(1)\n"
        "@router.get('/')\nasync def route(session: AsyncSession):\n    return StreamingResponse(rows(session))\n",
    ),
]
OFFLOADS = "def offload(function):\n    def inner(*args):\n        {}\n    return inner\n@offload\n"
WRAPPED = [
    # a decorator whose plain wrapper has a thread run the function: the call is right once the wrapper calls it
    *(
        Left(
            f"import threading\n{OFFLOADS.format(runs)}{LOAD}{ROUTE}load(1)  # CV022e CV010e\n",
            f"{OFFLOADS.format('return function(*args)')}{A_LOAD}{A_ROUTE}await load(1)\n",
        )
        for runs in (
            "threading.Thread(target=function, args=args).start()",
            "thread = threading.Thread(target=function, args=args)\n        thread.start()\n        return thread",
            "return made.submit(function, *args)",
        )
    ),
]
RUNS = "async def fetch():\n    return 1\ndef go():\n    return asyncio.run(fetch())\n"
NOTHING_LEFT = [
    # Only its event loop made it a coroutine, which nothing shows by then: the README says so.
    Left(f"{RUNS}JOBS = {{'a': go}}  # CV022e -\nasync def main(kind):\n    return JOBS[kind](), go()\n"),
    Left(
        f"{RUNS}class View:\n    @property\n    def size(self):\n        return go()  # CV030e -\nasync def main():\n"
        "    return go(), View().size\n"
    ),
]
BOOKS = "from kwik.models import Base\nfrom sqlalchemy.orm import Mapped\nclass Book(Base):\n    title: Mapped[str]\n"
GIVES_BOOK = {
    "session.get(Book, 1)": "",
    "found(session)": "def found(session: Session) -> Book:\n    return session.get(Book, 1)\n",
    "Shop(session).book()": (
        "class Shop:\n    def __init__(self, session: Session):\n        self.session = session\n"
        "    def book(self) -> Book | None:\n        return self.session.get(Book, 1)\n"
    ),
}
EXPIRED = [
    Left(
        f"{BOOKS}{helper}@router.get('/')\ndef route(session: Session):\n    book = {given}\n    session.{expires}()\n"
        "    return book.title  # CV037r CV037r\n"
    )
    for expires in ("rollback", "expire_all")
    for given, helper in GIVES_BOOK.items()
]
KINDS = {
    "given": GIVEN,
    "table": TABLES,
    "object": OBJECTS,
    "named": NAMED,
    "test": OF_TESTS,
    "engine": ENGINES,
    "generator": GENERATORS,
    "decorator": WRAPPED,
    "event loop": NOTHING_LEFT,
    "expired": EXPIRED,
}
ROWS = [pytest.param(left, id=f"{kind}-{number}") for kind, rows in KINDS.items() for number, left in enumerate(rows)]


@pytest.mark.parametrize("left", [row for row in ROWS if row.values[0].source])
def test_what_a_conversion_leaves_to_do(tmp_path: Path, left: Left) -> None:
    """The second run says it again, as long as nobody has corrected it, and changes nothing."""
    files = {"src/app/m.py": HEADER + left.source} | ({"tests/test_m.py": HEADER + left.test} if left.test else {})
    write_files(tmp_path, {"pyproject.toml": ""} | files)
    _, first = run(tmp_path)
    assert first == announced(files, 1)
    files = {name: (tmp_path / name).read_text() for name in files}
    result, second = run(tmp_path)
    assert (result.sources, second) == ({}, announced(files, 2))
    texts = [re.sub("`[^`]*`", "", entry.message) for entry in result.entries]
    assert not [text for text in texts if re.search(r"\bbecomes?\b", text)], "nothing becomes anything in this run"


@pytest.mark.parametrize("left", [row for row in ROWS if row.values[0].right])
def test_what_somebody_has_corrected(tmp_path: Path, left: Left) -> None:
    """
    Right code of 2.0 does not change, and has no entry.

    But a function that stays sync, with a sync session, has the review that asks whether async code runs it.
    """
    settings = f'[tool.kwik-migrate]\nasync_roots = ["{left.roots}"]\n' if left.roots else ""
    write_files(tmp_path, {"pyproject.toml": settings, "src/app/m.py": HEADER + left.right})
    result, entries = run(tmp_path)
    assert (result.sources, [entry for entry in entries if entry[-1] != "CV021r"]) == ({}, [])


A_TRY = "    def inner(n):\n        try:\n            return function(n)\n"
AUDIT = f"def audit(function):\n{A_TRY}        finally:\n            made()\n    return inner\n"
MADE_ROWS = (
    "def rows(session: Session = Depends(made)):\n    yield session.scalar(1)\n"
    "@router.get('/')\ndef route(n=Depends(rows)):\n    ...\n"
)
ONLY_THE_CALLEE = {
    # what is given to a function of the project
    "given": (
        f"{LOAD}{RETRY}{ROUTE}return retry(load, 1)  # CV022e CV010e\n",
        {"def retry(function, *args):\n    return": "async def retry(function, *args):\n    return await"},
    ),
    "given on": (
        (
            f"{LOAD}{RETRY}def twice(function):\n    return retry(function, 1), 2\n"
            f"{ROUTE}return twice(load)  # CV022e CV010e\n"
        ),
        {"def twice(function):\n    return": "async def twice(function):\n    return await"},
    ),
    "thread": (
        (
            f"{LOAD}def offload(function):\n    made(asyncio.to_thread(function, 1))\n"
            f"{ROUTE}offload(load)  # CV022e CV010e\n"
        ),
        {
            "def offload(function):\n    made(asyncio.to_thread(function, 1))": (
                "async def offload(function):\n    await function(1)"
            )
        },
    ),
    # what a table or an object has
    "table": (
        (
            f"{LOAD}HANDLERS = {{'a': load}}  # CV022e -\ndef pick(kind):\n    return HANDLERS[kind](1)\n"
            f"{ROUTE}return pick(kind)  # - CV010e\n"
        ),
        {"def pick(kind):\n    return": "async def pick(kind):\n    return await"},
    ),
    "loop": (
        (
            f"{LOAD}JOBS = [load]  # CV022e -\ndef work():\n    for job in JOBS:\n        job(1)\n"
            "def script():\n    work()  # - CV010e\n"
        ),
        {"def work": "async def work", "        job(1)": "        await job(1)"},
    ),
    "object": (
        f"{LOAD}{BUS}    def fire(self):\n        self.function(1)\n{ROUTE}Bus(load).fire()  # CV022e CV010e\n",
        {"def fire(self):\n        self": "async def fire(self):\n        await self"},
    ),
    "closure": (
        (
            f"{LOAD}def make(n):\n    def inner():\n        return load(n)\n    return inner  # CV011r -\n"
            f"def use():\n    return make(1)()  # CV022e -\n{ROUTE}return use()  # - CV010e\n"
        ),
        {"def use():\n    return": "async def use():\n    return await"},
    ),
    # what a decorator does: the calls of the function are awaited since the first run
    "decorator": (
        f"{AUDIT.replace('function(n)', 'function(n)  # CV022e -')}@audit\n{LOAD}{ROUTE}return load(1)\n",
        {"def inner(n)": "async def inner(n)", "return function(n)": "return await function(n)"},
    ),
    # what cannot await
    "property": (
        (
            f"{LOAD}class Shelf:\n    @property\n    def first(self):\n        return load(1)  # CV030e -\n"
            f"{ROUTE}return Shelf().first()  # - CV010e\n"
        ),
        {"    @property\n    def first(self):\n        return": "    async def first(self):\n        return await"},
    ),
    "constructor": (
        (
            f"{LOAD}class Shelf:\n    def __init__(self):\n        self.first = load(1)  # CV030e -\n"
            f"{ROUTE}return Shelf().start()  # - CV010e\n"
        ),
        {"def __init__(self):\n        self.first =": "async def start(self):\n        self.first = await"},
    ),
    "lambda": (
        (
            f"{LOAD}def first(ns):\n    return min(ns, key=lambda n: load(n))  # CV030e -\n"
            f"{ROUTE}return first(kind)  # - CV010e\n"
        ),
        {"def first": "async def first", "min(ns, key=lambda n: load(n))": "min([await load(n) for n in ns])"},
    ),
    "generator expression": (
        f"{LOAD}def has(ns):\n    return any(load(n) for n in ns)  # CV034e -\n{ROUTE}return has(kind)  # - CV010e\n",
        {"def has": "async def has", "any(load(n) for n in ns)": "any([await load(n) for n in ns])"},
    ),
    "async generator": (
        f"{MADE_ROWS}def total():\n    return sum(rows(1))  # CV022e -\ndef script():\n    total()  # - CV010e\n",
        {"def total": "async def total", "sum(rows(1))": "sum([row async for row in rows(1)])"},
    ),
    # an engine that is an async one by then
    "engine": (
        f"{ENGINE}def close(own):\n    own.dispose()  # CV022e CV022e\ndef script():\n    close(engine)\n",
        {"def close(own):": "def close(own: 'sqlalchemy.ext.asyncio.AsyncEngine'):"},
    ),
    "session": (
        (
            f"{ENGINE}def count():\n    s = create_session(engine)  # CV022e -\n    return s.scalar(1)\n"
            "def script():\n    count()  # - CV010e\n"
        ),
        {
            "def count():\n    s = create_session": "async def count():\n    s = made.create_async_session",
            "return s.scalar": "return await s.scalar",
        },
    ),
    # what a function that stays sync makes for async code, which needs no ``await``
    **{
        name: (
            f"KEPT = {{}}\n{ENGINE}def install(name):\n    KEPT[name] = {name}({given})  # CV022e -\n{ROUTE}{uses}\n",
            {
                "KEPT = {}": f"from kwik.database import {name.replace('create', 'create_async')}\nKEPT = {{}}",
                f"= {name}(": f"= {name.replace('create', 'create_async')}(",
            },
        )
        for name, given, uses in (
            ("create_engine", "name", "with create_session(KEPT[kind]) as s:\n        return s.scalar(1)"),
            ("create_session", "engine", "return KEPT[kind].scalar(1)"),
            ("create_session_factory", "engine", "with KEPT[kind]() as s:\n        return s.scalar(1)"),
        )
    },
    # what a script starts, and a fake
    "script": (
        (
            f"{LOAD}def main(n):\n    print(partial(load, n)())  # CV022e -\nif __name__ == '__main__':\n"
            "    main(1)  # - CV010e\n"
        ),
        {"def main": "async def main", "print(partial": "print(await partial"},
    ),
}


@pytest.mark.parametrize("kind", ONLY_THE_CALLEE)
def test_what_calls_a_function_that_somebody_has_corrected(tmp_path: Path, kind: str) -> None:
    """The next run corrects the callers or names them, when nobody has looked at them yet."""
    source, edits = ONLY_THE_CALLEE[kind]
    files = {"src/app/m.py": HEADER + source}
    write_files(tmp_path, {"pyproject.toml": ""} | files)
    assert run(tmp_path)[1] == announced(files, 1)
    path = tmp_path / "src/app/m.py"
    text = path.read_text()
    for old, new in edits.items():
        assert old in text, old
        text = text.replace(old, new)
    path.write_text(text)
    assert run(tmp_path)[1] == announced({"src/app/m.py": text}, 2)


KEEPS = """class Bus:
    def __init__(self):
        self._handlers: dict[str, list] = {}
    def on(self, name, handler):
        KEEP
    def publish(self, name, *args):
        GIVES
bus = Bus()
"""
ACTIONS = """ACTIONS = {}
def action(name):
    def register(function):
        KEEP  # CV022e CV022e -
        return function
    return register
"""
REGISTRIES = {
    "an event bus": (
        (
            f"{LOAD}{KEEPS}bus.on('a', load)  # CV022e CV022e -\n{ROUTE}bus.publish('a', kind)  # - - CV010e\n".replace(
                "KEEP", "self._handlers.setdefault(name, []).append(handler)"
            ).replace("GIVES", "for handler in self._handlers.get(name, []):\n            handler(*args)")
        ),
        {"def publish": "async def publish", "    handler(*args)": "    await handler(*args)"},
    ),
    "an event bus with one handler for each name": (
        (
            f"{LOAD}{KEEPS}bus.on('a', handler=load)  # CV022e CV022e -\n"
            f"{ROUTE}bus.publish('a', kind)  # - - CV010e\n".replace("KEEP", "self._handlers[name] = handler")
        ).replace("GIVES", "self._handlers[name](*args)"),
        {"def publish": "async def publish", "self._handlers[name](*args)": "await self._handlers[name](*args)"},
    ),
    "a function that puts it there with another one": (
        (
            f"{LOAD}HANDLERS = {{}}\ndef add(name, handler):\n    HANDLERS.setdefault(name, []).append(handler)\n"
            "def install(function):\n    add('a', function)\ninstall(load)  # CV022e CV022e -\n"
            f"def fire(kind):\n    for handler in HANDLERS.get(kind, []):\n        handler(1)\n"
            f"{ROUTE}fire(kind)  # - - CV010e\n"
        ),
        {"def fire": "async def fire", "        handler(1)": "        await handler(1)"},
    ),
    "a decorator": (
        (
            f"{ACTIONS}@action('a')\n{LOAD}def act(kind):\n    return ACTIONS[kind](1)\n"
            f"{ROUTE}if act(kind):  # - - CV010e\n        return 1\n"
        ).replace("KEEP", "ACTIONS[name] = function"),
        {"def act(": "async def act(", "ACTIONS[kind](1)": "await ACTIONS[kind](1)"},
    ),
    "a decorator, for several functions of a name": (
        (
            f"{ACTIONS}@action('a')\n{LOAD}def act(kind):\n    for function in ACTIONS.get(kind, ()):\n"
            f"        function(1)\n{ROUTE}act(kind)  # - - CV010e\n"
        ).replace("KEEP", "ACTIONS.setdefault(name, []).append(function)"),
        {"def act(": "async def act(", "        function(1)": "        await function(1)"},
    ),
}
"""Registries whose functions nothing awaits: what the first run, a second one, and one after the edits say."""


def advice_with_a_root(results: list[tuple[ConvertResult, list[tuple[str, int, str]]]]) -> list[str]:
    """Return the advice of some runs that speaks of the setting."""
    fixes = [entry.fix or "" for result, _ in results for entry in result.entries]
    return [fix for fix in fixes if "async_roots" in fix]


UNTYPED = "async def load(db):\n    await db.scalar(1)\n"


@pytest.mark.parametrize(("load", "async_roots"), [(LOAD, []), (LOAD, ["app.m.load"]), (UNTYPED, [])])
@pytest.mark.parametrize("kind", REGISTRIES)
def test_what_calls_the_functions_of_a_registry(tmp_path: Path, kind: str, load: str, async_roots: list[str]) -> None:
    """
    It is named as long as it does not await them, whatever the settings say, and then what calls it is.

    So it is when somebody has made one of them ``async def`` and has not written the type of its session.
    """
    source, edits = REGISTRIES[kind]
    source = source.replace(LOAD, load)
    write_files(tmp_path, {"pyproject.toml": f"[tool.kwik-migrate]\nasync_roots = {async_roots}\n"})
    write_files(tmp_path, {"src/app/m.py": HEADER + source})
    path, results = tmp_path / "src/app/m.py", [run(tmp_path), run(tmp_path)]
    found = [entries for _, entries in results]
    if async_roots:
        assert not advice_with_a_root(results)
    for old, new in edits.items():
        assert path.read_text().count(old) == 1, old
        path.write_text(path.read_text().replace(old, new))
    found.append(run(tmp_path)[1])
    lines = enumerate(path.read_text().splitlines(), start=1)
    said = [(line, text.partition("  # ")[2].split()) for line, text in lines if "  # " in text]
    assert [[(line, code) for _, line, code in entries] for entries in found] == [
        [(line, codes[number]) for line, codes in said if codes[number] != "-"] for number in range(len(found))
    ]


@pytest.mark.parametrize("kind", REGISTRIES)
def test_a_function_of_a_registry_that_uses_a_session(tmp_path: Path, kind: str) -> None:
    """It stays sync until somebody makes it a root, and that is its one entry, also once what calls it awaits it."""
    source, edits = REGISTRIES[kind]
    for old, new in (
        (LOAD, "def load(s: Session):\n    s.scalar(1)\n"),
        ("def route(kind)", "def route(kind, session: Session)"),
        ("(kind)  # - - CV010e", "(kind, session)  # - - CV010e"),
        ("('a', kind)  # - - CV010e", "('a', session)  # - - CV010e"),
        ("def act(kind)", "def act(kind, s: Session)"),
        ("def fire(kind)", "def fire(kind, s: Session)"),
        ("ACTIONS[kind](1)", "ACTIONS[kind](s)"),
        ("handler(1)", "handler(s)"),
        ("function(1)", "function(s)"),
        ("if act(kind):", "if act(kind, session):"),
    ):
        source = source.replace(old, new)
    write_files(tmp_path, {"pyproject.toml": "[tool.kwik-migrate]\n", "src/app/m.py": HEADER + source})
    path, found = tmp_path / "src/app/m.py", [run(tmp_path)[1], run(tmp_path)[1]]
    for old, new in edits.items():
        old, new = (one.replace("(1)", "(s)") for one in (old, new))  # noqa: PLW2901
        assert path.read_text().count(old) == 1, old
        path.write_text(path.read_text().replace(old, new))
    found.append(run(tmp_path)[1])
    [place] = [line for line, text in enumerate(path.read_text().splitlines(), start=1) if "def load(" in text]
    assert [[code for _, _, code in entries if code != "CV010e"] for entries in found] == [["CV021e"]] * len(found)
    assert found[-1][0][1] == place


SESSION_BY_NAME = [
    "async def load(db):\n    await db.commit()\n",
    "async def load(context):\n    return await context.session.scalars(1)\n",
    "async def load(request):\n    async with request.state.db_session.begin():\n        ...\n",
    "async def load(db):\n    return [row async for row in await db.stream(1)]\n",
    "async def add(db):\n    await db.flush()\nasync def load(s):\n    await add(s)\n",
]
"""Functions that somebody made ``async def`` for a session, which has no type."""


@pytest.mark.parametrize("source", SESSION_BY_NAME)
def test_a_function_of_a_table_that_somebody_made_async_without_a_type(tmp_path: Path, source: str) -> None:
    """The name of the session and what is awaited of it show that the function is one of 2.0."""
    source += f"TABLE = {{'a': load}}\n{ROUTE}TABLE[kind](made())\n"
    write_files(tmp_path, {"pyproject.toml": "", "src/app/m.py": HEADER + source})
    assert [code for _, _, code in run(tmp_path)[1]] == ["CV022e"]


@pytest.mark.parametrize(
    "source",
    [
        # what other clients have, and what no session takes
        "async def load(session):\n    return await session.get('https://example.com')\n",
        "async def load(session, url):\n    return await session.post(url)\n",
        "async def load(db):\n    await db.execute('SELECT 1')\n",
        "async def load(cache_db, key):\n    return await cache_db.get(key, None)\n",
        "async def load(client):\n    await client.close()\n",
        # what the type or the callers in sight say
        "from vendor import Database\nasync def load(db: Database):\n    await db.commit()\n",
        (
            "from vendor import Database\nasync def load(db):\n    await db.commit()\nasync def go():\n"
            "    await load(Database())\n"
        ),
        # what nothing awaits
        "async def load(db):\n    db.add(1)\n",
    ],
)
def test_a_function_of_a_table_that_was_a_coroutine_before(tmp_path: Path, source: str) -> None:
    """Nothing shows that a conversion made it one: code that works awaits what it gives."""
    source += f"TABLE = {{'a': load}}\n{ROUTE}TABLE[kind](made())\n"
    write_files(tmp_path, {"pyproject.toml": "", "src/app/m.py": HEADER + source})
    assert run(tmp_path)[1] == []


CONFIGURED = [
    # what the project does with it in sight
    f"{LOAD}{RETRY}{ROUTE}if retry(load, 1):  # CV022e CV022e\n        return 1\n",
    f"{LOAD}HANDLERS = {{'a': load}}  # CV022e CV022e\n{ROUTE}if HANDLERS[kind](1):\n        return 1\n",
    f"{LOAD}{BUS}    def fire(self):\n        self.function(1)\n{ROUTE}Bus(load).fire()  # CV022e CV022e\n",
    f"{LOAD}def offload(function):\n    made(asyncio.to_thread(function, 1))\noffload(load)  # CV022e CV022e\n",
    # A route, a dependency and the like is one whose coroutine is awaited too, where the framework calls it.
    f"{RETRY}@router.get('/')\n{LOAD}{ROUTE}retry(load, 1)  # CV022e CV022e\n",
    # Somebody has said that what is out of sight awaits it.
    f"{LOAD}made().add_job(load)\nHANDLERS = {{'a': load}}\nmade(handler=load)\n",
    f"{LOAD}def keep(function):\n    made(function)\n{ROUTE}keep(load)\n",
]


@pytest.mark.parametrize("source", CONFIGURED)
def test_what_the_project_does_with_a_configured_root(tmp_path: Path, source: str) -> None:
    """The setting speaks for code that is not in sight; what drops the coroutine in sight has its entry."""
    files = {"src/app/m.py": HEADER + source}
    write_files(tmp_path, {"pyproject.toml": '[tool.kwik-migrate]\nasync_roots = ["app.m:load"]\n'} | files)
    results = [run(tmp_path) for _ in range(2)]
    assert [entries for _, entries in results] == [announced(files, 1), announced(files, 2)]
    assert not advice_with_a_root(results)


A_ADD = (
    "from sqlalchemy.ext.asyncio import AsyncSession\nasync def add(session: AsyncSession, n):\n"
    "    session.add(n)\n    await session.flush()\n"
)
A_REPO = "class Repo:\n    async def go(self):\n        return await crud_users.get(entity_id=1, context=None)\n"
A_EACH = f"{A_LOAD}async def each(function, ns):\n    await asyncio.gather(*{{}})\n"
NEW = [
    # given away, as in a first run
    f"{A_ADD}{RETRY}{A_ROUTE}await made()\n    retry(add, kind, 1)  # - CV022e\n",
    f"{A_ADD}T = {{'a': add}}  # - CV022e\n{A_ROUTE}T[kind](made(), 1)\n",
    f"{A_ADD}{A_ROUTE}list(map(partial(add, made()), kind))  # - CV030e\n",
    f"{A_ADD}def pick(kind):\n    return min(kind, key=add)  # - CV030e\n",
    (
        f"{A_LOAD}async def main(kind):\n    await asyncio.gather(*map(load, kind))\n"
        "    return list(map(load, kind))  # - CV010e\n"
    ),
    # an ``await`` around what catches nothing any more
    (
        f"{A_LOAD}def log(function):\n    try:\n        return function(1)\n    except ValueError:\n        ...\n"
        "async def main():\n    await log(load)  # - CV022e\n"
    ),
    # a thread, whatever is awaited around it
    (
        f"{A_LOAD}def offload(function):\n    return asyncio.to_thread(function, 1)\n"
        "async def main(loop):\n    await offload(load)  # - CV022e\n"
        "    await loop.run_in_executor(None, partial(load, 1))  # - CV030e\n"
    ),
    # What these give are the items, and the coroutine that they get for each is always true.
    f"{A_LOAD}{A_ROUTE}await asyncio.gather(*filter(partial(load), kind))  # - CV030e\n",
    f"{A_LOAD}{A_ROUTE}await asyncio.gather(*filter(load, kind))  # - CV030e\n",
    f"{A_LOAD}{A_ROUTE}await asyncio.gather(*sorted(kind, key=partial(load)))  # - CV030e\n",
    f"{A_LOAD}{A_ROUTE}await asyncio.gather(*sorted(kind, key=load))  # - CV010e\n",
    f"{A_LOAD}{A_ROUTE}await max(kind, key=load)  # - CV030e\n",
    f"{A_EACH.format('filter(function, ns)')}{A_ROUTE}await each(load, kind)  # - CV022e\n",
    f"{A_EACH.format('sorted(ns, key=function)')}{A_ROUTE}await each(load, kind)  # - CV022e\n",
    # a coroutine that a function gives back, or gives to something else
    f"{A_ENGINE}def close(jobs):\n    jobs.append(engine.dispose())  # - CV011r\n",
    f"{A_ADD}def loose(db):\n    return db.flush()\nasync def main(session: AsyncSession):\n    await loose(session)\n",
    # An event loop in what was a coroutine before any conversion fails as it did.
    "async def main(ctx):\n    asyncio.run(*ctx)\n",
    # what a function inside a coroutine does with the object of an ``async with``
    (
        f"{A_ENGINE}from contextlib import asynccontextmanager\n@asynccontextmanager\nasync def scope():\n"
        "    async with create_async_session(engine) as s:\n        yield s\nasync def main():\n"
        "    async with scope() as s:\n        def inner():\n            s.flush()  # - CV022e\n        made(inner)\n"
    ),
    # a sync session for a coroutine, and an async one for a function that names the sync one
    f"{A_ADD}async def main():\n    await add(Session(eng), 1)  # - CV022e\n",
    f"{A_ADD}def script():\n    asyncio.run(add(n=1, session=Session(eng)))  # - CV022e\n",
    # but none in code that works on a sync connection, which is left alone
    f"{A_ADD}def work(c: sqlalchemy.Connection):\n    add(Session(eng), 1)\n",
    # wherever that is made: another entry for what makes it would have the same advice
    f"{A_ADD}async def main():\n    s = Session(eng)\n    await add(s, 1)  # - CV022e\n",
    f"{A_ADD}async def main():\n    with Session(eng) as s:\n        await add(s, 1)  # - CV022e\n",
    (
        f"{A_ENGINE}def size(s: Session):  # - CV021r\n    return s.scalar(1)\n"
        "def script():\n    return size(create_async_session(engine))  # - CV022e\n"
    ),
    # a method in the place of a coroutine
    f"{A_REPO}class Mine(Repo):\n    def go(self):  # - CV011r\n        return 1\n",
    f"{A_REPO}{A_LOAD}class Mine(Repo):\n    def go(self):\n        load(1)  # - CV010e\n",
    (
        f"{A_REPO}{A_LOAD}class Mine(Repo):\n    def go(self):\n        return load(1)\n"
        "class Other(Repo):\n    def go(self):\n        return super().go()\n"
        "class Third(Repo):\n    def go(self):\n        return asyncio.sleep(0, 1)\n"
    ),
    f"class Base:\n    def go(self):\n        raise NotImplementedError\n{A_REPO.replace('Repo', 'Repo(Base)')}",
    # decorated functions, and one that another function gives back
    (
        f"def audit(function):\n    def inner(n):\n        return function(n)\n    return inner\n@audit\n{A_LOAD}"
        "def make(n):\n    async def inner():\n        return await crud_users.get(entity_id=n, context=None)\n"
        f"    return inner\n{A_ROUTE}await load(1)\n    load(2)  # - CV010r\n    make(1)()  # - CV010r\n"
    ),
    # generators that are async already
    (
        f"async def rows():\n    yield {'await crud_users.get(entity_id=1, context=None)'}\n"
        "from fastapi.responses import StreamingResponse\n@router.get('/')\nasync def route():\n"
        "    await made()\n    return StreamingResponse(rows())\n"
        "async def main():\n    return [row for row in rows()]  # - CV022e\n"
    ),
    # of a variable with several values, it is not known which one is read
    (
        f"async def rows():\n    yield {'await crud_users.get(entity_id=1, context=None)'}\n"
        "def main(flag):\n    found = made(1)\n    if flag:\n        found = rows()\n    return list(found)\n"
    ),
    # a lambda gets the sync connection, whatever has its name around it
    (
        f"{A_ENGINE}async def main():\n    async with engine.begin() as c:\n"
        "        await c.run_sync(lambda c: sqlalchemy.MetaData().create_all(c))\n"
    ),
]


A_RETRY = "async def retry(function, *args):\n    return await function(*args)\n"
A_TABLE = f"{A_LOAD}T = {{'a': load}}\n"
A_ACT = f"{A_ROUTE}return act(kind)  # - CV010e\n"
CORRECTED = [
    # what is given to a function of the project, also through another one, by its name or in a loop
    f"{A_LOAD}{A_RETRY}{A_ROUTE}return retry(load, 1)  # - CV010e\n",
    f"{A_LOAD}{A_RETRY}{A_ROUTE}if retry(function=load):  # - CV010e\n        return 1\n",
    f"{A_LOAD}{A_RETRY}def script():\n    retry(load, 1)  # - CV010e\n",
    (
        f"{A_LOAD}async def act(function):\n    for _ in range(3):\n        try:\n"
        f"            return await function(1)\n        except ValueError:\n            continue\n"
        f"{A_ROUTE}x = act(load)  # - CV010e\n    return x\n"
    ),
    f"{A_LOAD}async def act(function):\n    job = function(1)\n    return await job\n{A_ROUTE}act(load)  # - CV010e\n",
    f"{A_LOAD}async def act(function):\n    go = function\n    await go(1)\n{A_ROUTE}act(load)  # - CV010e\n",
    f"{A_LOAD}async def act(function):\n    await function()\n{A_ROUTE}act(partial(load, 1))  # - CV010e\n",
    (
        f"{A_LOAD}{A_RETRY}async def act(function):\n    return await retry(function, 1)\n"
        f"{A_ROUTE}return act(load)  # - CV010e\n"
    ),
    (
        f"{A_LOAD}async def act(function, ns):\n    async def one(n):\n        return await function(n)\n"
        f"    return await asyncio.gather(*(one(n) for n in ns))\n{A_ROUTE}return act(load, kind)  # - CV010e\n"
    ),
    # what a lambda gives that it is given
    f"{A_LOAD}{A_RETRY}{A_ROUTE}return retry(lambda: load(1))  # - CV010e\n",
    f"{A_RETRY}{A_ROUTE}return retry(lambda: crud_users.get(entity_id=1, context=None))  # - CV010e\n",
    # what a plain function gives back, also from one to the next
    f"{A_LOAD}{RETRY}async def act():\n    return await retry(load, 1)\n{A_ROUTE}return act()  # - CV010e\n",
    (
        f"{A_LOAD}{RETRY}async def act(function):\n    return await retry(function, 1), 2\n"
        f"{A_ROUTE}return act(load)  # - CV010e\n"
    ),
    (
        f"{A_TABLE}def pick(kind):\n    return T[kind](1)\nasync def act(kind):\n    return await pick(kind)\n{A_ACT}"
        "def later():\n    return load(1)\nasync def script():\n    await later()\nscript()  # - CV010e\n"
    ),
    # what one way through it awaits, whatever the others do
    (
        f"{A_LOAD}async def act(function):\n    function(1)\n    return await function(2)\n"
        f"{A_ROUTE}return act(  # - CV010e\n        load,  # - CV022e\n    )\n"
    ),
    # what is taken out of a table
    f"{A_TABLE}async def act(kind):\n    return await T[kind](1)\n{A_ACT}",
    f"{A_TABLE}async def act(kind):\n    return await T.get(kind)(1)\n{A_ACT}",
    f"{A_TABLE}async def act(kind):\n    job = T[kind]\n    return await job(1)\n{A_ACT}",
    (
        f"{A_TABLE}async def act(kind):\n    if (job := T.get(kind)) is None:\n        return None\n"
        f"    return await job(1)\n{A_ACT}"
    ),
    f"{A_TABLE}async def act(kind):\n    for job in T.values():\n        await job(kind)\n{A_ACT}",
    f"{A_TABLE}async def act(kind):\n    await asyncio.gather(*(job(kind) for job in T.values()))\n{A_ACT}",
    (
        f"{A_TABLE}async def act(kind):\n    return await T[kind](1)\n"
        "if __name__ == '__main__':\n    act('a')  # - CV010e\n"
    ),
    # what an object has
    (
        f"{A_LOAD}{BUS}    async def fire(self):\n        await self.function(1)\n"
        f"{A_ROUTE}Bus(load).fire()  # - CV010e\n"
    ),
    (
        f"{A_LOAD}class Desk:\n    def __init__(self):\n        self.jobs = {{'a': load}}\n"
        "    async def act(self, kind):\n        return await self.jobs[kind](1)\n"
        f"{A_ROUTE}return Desk().act(kind)  # - CV010e\n"
    ),
    # It awaits only what was a coroutine before any conversion.
    f"async def job():\n    ...\n{A_RETRY}{A_ROUTE}await made(retry(job))\n",
]


@pytest.mark.parametrize("source", [*NEW, *CORRECTED])
def test_code_that_is_written_after_a_conversion(tmp_path: Path, source: str) -> None:
    """What it does with functions and engines that are async by then is read as that of the code before it."""
    files = {"src/app/m.py": HEADER + source}
    write_files(tmp_path, {"pyproject.toml": ""} | files)
    result, entries = run(tmp_path)
    assert (result.sources, entries) == ({}, announced(files, 2))


SIZE = f"{A_LOAD}def size(n):\n    return 1\n"
MIXED = f"{SIZE}T = {{'a': load, 'b': size}}  # - CV022e\n{A_ROUTE}"
PLAIN = [
    f"{MIXED}return await T[kind](1)\n",
    f"{MIXED}job = T.get(kind)\n    return await job(1)\n",
    f"{MIXED}for job in T.values():\n        await job(1)\n",
    f"{SIZE}JOBS = [(1, load), (2, size)]  # - CV022e\n{A_ROUTE}return [await job(n) for n, job in JOBS]\n",
    f"{SIZE}T = {{'a': load, 'b': partial(size, 1)}}  # - CV022e\n{A_ROUTE}return await T[kind]()\n",
    (
        f"{SIZE}{BUS}    async def fire(self):\n        await self.function(1)\n"
        f"{A_ROUTE}await Bus(size).fire()  # - CV022e\n"
    ),
    f"{SIZE}{A_RETRY}{A_ROUTE}await retry(load, 1)\n    await retry(size, 1)  # - CV022e\n",
    f"{SIZE}{A_RETRY}{A_ROUTE}await retry(partial(size, 1))  # - CV022e\n",
    (
        f"{SIZE}{A_RETRY}async def twice(function):\n    await retry(function, 1)\n"
        f"{A_ROUTE}await twice(size)  # - CV022e\n"
    ),
    # The entry is that of ``load``: where some calls are awaited and others are not, the code tells them apart.
    f"{MIXED}return T[kind](1) if kind == 'b' else await T[kind](1)\n",
]
"""Code that awaits what a plain function gives: all have the body ``return 1``, which ``BODIES`` take the place of."""
BODIES = {
    # what says for certain that there is nothing to await
    "def size(n):\n    made(n)\n": True,
    "def size(n):\n    if n:\n        return None\n    return {'n': n}\n": True,
    "def size(n):\n    return n in (1, 2) or not n\n": True,
    "def size(n):\n    if n:\n        return 1\n    raise ValueError\n": True,
    "def size(n) -> int | None:\n    return made(n)\n": True,
    "def size(n) -> None:\n    made(n)\n": True,
    "class Book:\n    ...\ndef size(n) -> 'Book':\n    return made(n)\n": True,
    # and what does not
    "def size(n):\n    return made(n)\n": False,
    "def size(n):\n    return n\n": False,
    "def size(n) -> object:\n    return made(n)\n": False,
    "from vendor import Thing\ndef size(n) -> Thing:\n    return made(n)\n": False,
    "from collections.abc import Awaitable\ndef size(n) -> Awaitable[int]:\n    return made(n)\n": False,
    "class Job:\n    def __await__(self):\n        yield\ndef size(n) -> Job:\n    return made(n)\n": False,
    "class Job(made(1)):\n    ...\ndef size(n) -> Job:\n    return made(n)\n": False,
    "def size(n) -> int:\n    return load(n)  # - CV010e\n": False,
    "def size(n):\n    made(n)\n    raise ValueError\n": False,
    "@made\ndef size(n):\n    return 1\n": False,
}
KNOWS = [
    f"{MIXED}job = T[kind]\n    return await job(1) if asyncio.iscoroutinefunction(job) else job(1)\n",
    f"{MIXED}found = T[kind](1)\n    return await found if asyncio.iscoroutine(found) else found\n",
    (
        f"{SIZE}def is_async(function):\n    return asyncio.iscoroutinefunction(function)\n"
        "async def call(function):\n    if is_async(function):\n        return await function(1)\n"
        f"    return function(1)\n{A_ROUTE}await call(size)\n"
    ),
    # what ``async with`` enters
    (
        f"{A_LOAD}class Unit:\n    ...\ndef unit() -> Unit:\n    return made()\nT = [unit]\n"
        f"{A_ROUTE}async with T[0]() as s:\n        ...\n"
    ),
    # a method in the place of a coroutine has its own entry
    (
        "class Repo:\n    async def go(self):\n        await crud_users.get(entity_id=1, context=None)\n"
        f"class Mine(Repo):\n    def go(self):  # - CV011r\n        return 1\nT = [Repo().go, Mine().go]\n"
        f"{A_ROUTE}await T[0]()\n"
    ),
]


@pytest.mark.parametrize(
    "source",
    [
        *PLAIN,
        *(PLAIN[0].replace("def size(n):\n    return 1\n", body) for body, is_plain in BODIES.items() if is_plain),
        *(
            PLAIN[0].replace("def size(n):\n    return 1\n", body).replace("  # - CV022e", "")
            for body, is_plain in BODIES.items()
            if not is_plain
        ),
        *(source.replace("  # - CV022e", "") for source in KNOWS),
    ],
)
def test_a_plain_function_whose_result_is_awaited(tmp_path: Path, source: str) -> None:
    """It is wrong beside coroutines once somebody awaits all of them, unless the code asks or its result is unknown."""
    files = {"src/app/m.py": HEADER + source}
    write_files(tmp_path, {"pyproject.toml": ""} | files)
    result, entries = run(tmp_path)
    assert (result.sources, entries) == ({}, announced(files, 2))


A_ROWS = "async def rows(n):\n    yield await crud_users.get(entity_id=n, context=None)\n"
READ_AS_SYNC = [
    *("'-'.join(rows(1))", "x.extend(rows(1))", "x.writerows(rows(1))", "frozenset(rows(1))", "map(str, rows(1))"),
    *("islice(rows(1), 3)", "deque(rows(1))", "a, b = rows(1)", "[a, *b] = rows(1)", "made(x in rows(1))"),
    *("rows(1).send(None)", "rows(1).close()", "with closing(rows(1)) as x: ...", "for row in (x := rows(1)): ..."),
]


@pytest.mark.parametrize("code", READ_AS_SYNC)
def test_what_reads_an_async_generator_as_a_sync_one(tmp_path: Path, code: str) -> None:
    """Python fails there, or takes the generator for one value."""
    source = f"from collections import deque\nfrom contextlib import closing\nfrom itertools import islice\n{A_ROWS}"
    files = {"src/app/m.py": f"{HEADER}{source}def main(x):\n    {code}  # - CV022e\n"}
    write_files(tmp_path, {"pyproject.toml": ""} | files)
    result, entries = run(tmp_path)
    assert (result.sources, entries) == ({}, announced(files, 2))
    assert [entry.fix for entry in result.entries] == [findings.READ_IT]


GENERATORS_ELSEWHERE = [
    # from a variable, from an attribute, and from what another function gives back
    f"{A_ROWS}def main():\n    if (found := rows(1)):  # - CV022e\n        return list(found)\n",
    (
        f"{A_ROWS}class Report:\n    def start(self):\n        self.rows = rows(1)  # - CV022e\n"
        "    def write(self):\n        return list(self.rows)\n"
    ),
    f"{A_ROWS}def all_rows():\n    return rows(1)  # - CV022e\ndef main():\n    return list(all_rows())\n",
    # from where the function is given or kept
    f"{A_ROWS}def read(function):\n    return list(function(1))\n{A_ROUTE}made(read(rows))  # - CV022e\n",
    f"{A_ROWS}T = {{'a': rows}}  # - CV022e\n{A_ROUTE}return [row for row in T[kind](1)]\n",
    (
        f"{A_ROWS}{BUS}    def fire(self):\n        for row in self.function(1):\n            made(row)\n"
        f"{A_ROUTE}Bus(rows).fire()  # - CV022e\n"
    ),
    (
        "from contextlib import asynccontextmanager\n@asynccontextmanager\n"
        f"{A_ROWS}def read(unit):\n    with unit(1) as n:  # - CV022e\n        return n\n{A_ROUTE}made(read(rows))\n"
    ),
]
RIGHT = [
    # a connection that the callers enter, or await
    (
        f"{A_ENGINE}def connected():\n    return engine.connect()\nasync def main():\n"
        "    async with connected() as c:\n        await c.execute(1)\n"
        "    d = await connected()\n    await d.close()\n"
    ),
    # a generator that was an async one before, wherever it is read
    f"{A_ROWS}async def main():\n    await rows(1).asend(None)\n    await rows(1).aclose()\n",
    f"{A_ROWS}def all_rows():\n    return rows(1)\nasync def main():\n    return [row async for row in all_rows()]\n",
    f"{A_ROWS}async def read(function):\n    return [row async for row in function(1)]\n{A_ROUTE}await read(rows)\n",
    f"{A_ROWS}T = {{'a': rows}}\n{A_ROUTE}return [row async for row in T[kind](1)]\n",
    (
        f"from fastapi.responses import StreamingResponse\n{A_ROWS}T = {{'a': rows}}\n"
        f"{A_ROUTE}return StreamingResponse(T[kind](1))\n"
    ),
    (
        f"{A_ROWS}{BUS}    async def fire(self):\n        async for row in self.function(1):\n            made(row)\n"
        f"{A_ROUTE}await Bus(rows).fire()\n"
    ),
    (
        "from contextlib import asynccontextmanager\n@asynccontextmanager\n"
        f"{A_ROWS}async def read(unit):\n    async with unit(1) as n:\n        return n\n"
        f"{A_ROUTE}await read(rows)\n    made(rows)\n"
    ),
    # one of a table, when it is what somebody asked for
    f"{A_LOAD}RUNS = [load]\n{A_ROUTE}if kind in RUNS:\n        await kind(1)\n",
    # many coroutines, of a ``partial``
    f"{A_LOAD}{A_ROUTE}await asyncio.gather(*map(partial(load), kind))\n",
    f"from itertools import starmap\n{A_LOAD}{A_ROUTE}await asyncio.gather(*starmap(load, kind))\n",
    (
        f"{A_LOAD}{RETRY}async def each(function, ns):\n    await asyncio.gather(*map(function, ns), retry(function))\n"
        f"{A_ROUTE}await each(load, kind)\n"
    ),
    # coroutines that are kept and awaited later, or given back from a variable
    (
        f"{A_TABLE}{A_ROUTE}jobs = {{name: function(1) for name, function in T.items()}}\n"
        "    return {name: await job for name, job in jobs.items()}\n"
    ),
    f"{A_LOAD}{RETRY}{A_ROUTE}return await asyncio.gather(*([retry(load, 1)] + [retry(load, 2)]))\n",
    (f"{A_LOAD}{RETRY}def once():\n    job = retry(load, 1)\n    return job\n{A_ROUTE}return await once()\n"),
    f"{A_LOAD}{RETRY}async def twice(function):\n    return await retry(function, 1), 2\n{A_ROUTE}await twice(load)\n",
    # what an async engine gives, and code in sight runs
    f"{A_ENGINE}def close():\n    return engine.dispose()\ndef script():\n    asyncio.run(close())\n",
]
TAKES_ENGINE = f"{A_ENGINE}from sqlalchemy.ext.asyncio import AsyncEngine\ndef close(own: AsyncEngine):\n"
OPEN = [
    # where a coroutine goes to code that is not known, that may await it
    (
        f"{A_LOAD}{RETRY}{A_ROUTE}queue = asyncio.Queue()\n    await queue.put(retry(load, 1))  # - CV011r\n"
        "    return await (await queue.get())\n"
    ),
    f"{A_LOAD}{RETRY}{A_ROUTE}go = lambda: retry(load, 1)  # - CV011r\n    return await go()\n",
    f"{A_TABLE.rstrip()}  # - CV011r\n{A_ROUTE}made(T[kind](1))\n",
    f"{A_ENGINE}async def main():\n    made(loose(engine))\ndef loose(own):\n    made(own.dispose())  # - CV011r\n",
    # a default that is kept, and not called there
    (
        f"from dataclasses import dataclass, field\n{A_LOAD}@dataclass\nclass Spec:\n"
        f"    function: object = field(default=load)  # - CV011r\n{A_ROUTE}return await Spec().function(1)\n"
    ),
    (
        f"from pydantic import Field\n{A_LOAD}class Spec(BaseModel):\n"
        f"    function: object = Field(default=load)  # - CV011r\n{A_ROUTE}return await Spec().function(1)\n"
    ),
    # of what a parameter is annotated with, the calls show that it is that
    (
        f"{TAKES_ENGINE}    own.dispose()  # - CV022e\n    made(own.dispose())  # - CV011r\n"
        "def script():\n    close(engine)\n"
    ),
    f"{TAKES_ENGINE}    return own.dispose()  # - CV011r\ndef script():\n    return close(engine)\n",
    f"{TAKES_ENGINE}    return own.dispose()\ndef script():\n    asyncio.run(close(engine))\n",
    f"{TAKES_ENGINE}    with own.connect() as c:  # - CV022e\n        c.execute(1)\ndef script():\n    close(engine)\n",
    (
        f"{TAKES_ENGINE}    deep(own)\ndef deep(own: AsyncEngine):\n    own.dispose()  # - CV022e\n"
        "def script():\n    close(engine)\n"
    ),
    f"{TAKES_ENGINE}    own.dispose()\n",
    # what a function gives back, and its caller to something unknown
    f"{A_ENGINE}def close():\n    return engine.dispose()  # - CV011r\ndef main(jobs):\n    jobs.append(close())\n",
    (
        f"{A_ENGINE}def close(own):\n    return own.dispose()  # - CV011r\n"
        "def main(jobs):\n    jobs.append(close(engine))\n"
    ),
    # an async generator that something unknown gets
    f"{A_ROWS}made().add(rows)  # - CV011r\n",
    # what a function gives back that nothing in sight calls
    f"{A_ENGINE}def close():\n    return engine.dispose()  # - CV011r\n",
    f"{A_ENGINE}def connected():\n    return engine.raw_connection()  # - CV011r\n",
]


@pytest.mark.parametrize("source", [*GENERATORS_ELSEWHERE, *RIGHT, *OPEN])
def test_code_that_may_be_right(tmp_path: Path, source: str) -> None:
    """An edit is asked for where the code is wrong for certain; where that is not known, somebody has to look."""
    files = {"src/app/m.py": HEADER + source}
    write_files(tmp_path, {"pyproject.toml": ""} | files)
    result, entries = run(tmp_path)
    assert (result.sources, entries) == ({}, announced(files, 2))


KEEPS_BUILD = (
    "class Kind:\n    def __init__(self, build):\n        self.build = build\n"
    f"{LOAD}KIND = Kind(load)  # CV022e CV022e\n{ROUTE}return KIND.build(1)\n"
)
"""An object that keeps a function under the name of the method below."""
BUILDERS = (
    f"{KEEPS_BUILD}class Builder:\n    def build(self, session: Session):\n        return session.scalar(1)\n"
    "class Seeded(Builder):\n    def build(self, session: Session):\n        {}\n"
    "@router.get('/seeded')\ndef seeded(session: Session):\n    return Seeded().build(session)\n"
)
ABOVE = [
    "return super().build(session)",
    "return super(Seeded, self).build(session) + 1",
    "return getattr(super(), 'build')(session)",
    "above = super()\n        return above.build(session)  # CV022e CV010r",
    "return (lambda: super(Seeded, self).build(session))()  # CV030e CV010r",
]


@pytest.mark.parametrize("body", ABOVE)
def test_the_method_above_where_an_object_keeps_a_function_of_that_name(tmp_path: Path, body: str) -> None:
    """What the attributes of an unknown object may be is asked once for each call."""
    files = {"src/app/m.py": HEADER + BUILDERS.format(body)}
    write_files(tmp_path, {"pyproject.toml": ""} | files)
    assert run(tmp_path)[1] == announced(files, 1)
    result, entries = run(tmp_path)
    assert (result.sources, entries) == ({}, announced(files, 2))


def test_a_coroutine_of_the_method_above_that_nothing_awaits(tmp_path: Path) -> None:
    """A statement drops it, and the object that keeps a function of that name does not speak for it."""
    files = {"src/app/m.py": HEADER + BUILDERS.format("return super().build(session)")}
    write_files(tmp_path, {"pyproject.toml": ""} | files)
    source = run(tmp_path)[0].sources[(tmp_path / "src/app/m.py").resolve()]
    source = source.replace("return await super().build(session)", "super().build(session)  # - CV010e")
    write_files(tmp_path, files := {"src/app/m.py": source})
    result, entries = run(tmp_path)
    assert (result.sources, entries) == ({}, announced(files, 2))


@pytest.mark.parametrize("code", ["dispose()", "connect()", "raw_connection()"])
def test_what_code_that_stays_sync_gives_back_of_an_async_engine(tmp_path: Path, code: str) -> None:
    """It needs an engine of its own, whatever its callers do with the coroutine."""
    source = f"{A_ENGINE}def get():\n    return engine.{code}  # - CV020e\n"
    files = {"src/app/m.py": HEADER + source}
    write_files(tmp_path, {"pyproject.toml": '[tool.kwik-migrate]\nkeep_sync = ["app.m:get"]\n'} | files)
    result, entries = run(tmp_path)
    assert (result.sources, entries) == ({}, announced(files, 2))


REGISTERED = [
    f"@app.on_event('startup')\n{LOAD}",
    f"@app.exception_handler(ValueError)\n{LOAD}",
    f"@app.get('/')\n{LOAD}",
    f"def on(name):\n    return app.on_event(name)\n@on('startup')\n{LOAD}",
    f"{LOAD}app.exception_handler(ValueError)(load)\n",
    f"{LOAD}app.add_event_handler('startup', load)\n",
    f"{LOAD}app.add_exception_handler(ValueError, handler=load)\n",
    f"{LOAD}def start(tasks):\n    tasks.add_task(load, 1)\n",
]


@pytest.mark.parametrize("source", REGISTERED)
def test_what_is_registered_on_an_object_that_is_not_known(tmp_path: Path, source: str) -> None:
    """There is nothing to look at once somebody has said that what calls the function awaits it."""
    source = f"from vendor import app\n{source}"
    write_files(tmp_path, {"pyproject.toml": "", "src/app/m.py": HEADER + source})
    for _ in range(2):
        [entry] = run(tmp_path)[0].entries  # that nothing in sight calls the function is no second question
        assert (entry.code, entry.fix, roots.UNKNOWN_RECEIVER in entry.message) == ("CV011", findings.FOLLOW, True)
    settings = '[tool.kwik-migrate]\nasync_roots = ["app.m:load"]\n'
    write_files(tmp_path, {"pyproject.toml": settings, "src/app/m.py": HEADER + source})
    assert [run(tmp_path)[1] for _ in range(2)] == [[], []]


def test_what_is_registered_with_a_configured_root(tmp_path: Path) -> None:
    """The setting speaks for that function alone."""
    source = (
        f"from vendor import app\n{LOAD}def other():\n    ...\napp.exception_handler(KeyError)(load)\n"
        "app.exception_handler(ValueError)(other)  # CV011r CV011r\n@app.on_event('startup')  # CV011r CV011r\n"
        "def start(tasks):\n    tasks.add_task(load, other)  # CV011r CV011r\n"
    )
    files = {"src/app/m.py": HEADER + source}
    write_files(tmp_path, {"pyproject.toml": '[tool.kwik-migrate]\nasync_roots = ["app.m:load"]\n'} | files)
    assert [run(tmp_path)[1] for _ in range(2)] == [announced(files, 1), announced(files, 2)]


MAKER = (
    f"Local = create_session_factory(create_engine('x'))\n{ROUTE}with Local() as s:\n        s.execute(1)\n"
    "@router.get('/other')\ndef other():\n    "
)
JOB = "class Job:\n    def __init__(self):\n        self.s = Local()\n    def run(self):\n"
OF_MAKER = [
    # A session is only made there, and what uses it awaits.
    (
        f"{MAKER}return Service().read()\nclass Service:\n    def __init__(self):\n        self.session = Local()\n"
        "    def read(self):\n        return self.session.scalar(1)\n"
    ),
    f"{MAKER}return opened().scalar(1)\ndef opened():\n    session = Local()\n    made(session)\n    return session\n",
    # What is done with it is wrong, and not that it is made.
    (
        f"{MAKER}with unit() as s:\n        made(s)\n@contextmanager\n"
        "def unit():  # CV030e -\n    s = Local()\n    yield s\n    s.commit()  # - CV030e\n"
    ),
    f"{MAKER}...\ndef script():\n    s = Local()\n    s.execute(1)  # CV022e CV022e\n",
    # in a thread, where the class is converted when the function around its call could await it
    (
        f"import threading\n{MAKER}threading.Thread(target=Job().run).start()\n{JOB}"
        "        self.s.commit()  # CV030e CV030e\n"
    ),
    (
        f"import threading\n{MAKER}threading.Thread(target=work).start()\n{JOB}        self.s.commit()\n"
        "def work():\n    Job().run()  # CV030e CV010e\n"
    ),
    # A thread with a factory of its own works as before, and needs no other session.
    (
        f"import threading\n{MAKER}threading.Thread(target=work).start()\nOwn = create_session_factory(eng)\n"
        "Other = create_session_factory(create_engine('y'))\ndef work():\n    with Other() as s, Own() as t:\n"
        "        s.commit()\n        t.commit()\n"
    ),
]


@pytest.mark.parametrize("source", OF_MAKER)
def test_a_session_of_a_factory_that_async_code_needs(tmp_path: Path, source: str) -> None:
    """It is an async one wherever it is made, so the first run converts all that the second one would."""
    files = {"src/app/m.py": HEADER + source}
    write_files(tmp_path, {"pyproject.toml": ""} | files)
    (first, entries), (second, again) = run(tmp_path), run(tmp_path)
    assert (len(first.sources), second.sources) == (1, {})
    assert (entries, again) == (announced(files, 1), announced(files, 2))


def test_a_factory_that_a_sync_test_gives_an_async_engine(tmp_path: Path) -> None:
    """It stays as the first run has left it, and the test has its entry again."""
    source = f"{ENGINE}def opened(e: sqlalchemy.Engine):\n    return create_session(e)\n"
    test = (
        "import unittest\nfrom app.m import engine, opened\nclass TestIt(unittest.TestCase):\n"
        "    def test_it(self):\n        opened(engine).commit()  # CV054e CV054e\n"
    )
    files = {"src/app/m.py": HEADER + source, "tests/test_m.py": HEADER + test}
    write_files(tmp_path, {"pyproject.toml": ""} | files)
    assert run(tmp_path)[1] == announced(files, 1)
    result, entries = run(tmp_path)
    assert (result.sources, entries) == ({}, announced(files, 2))


@pytest.mark.parametrize("body", ["return create_session(e)", "return pick(e).dispose()", "return inner(e)", "made(e)"])
def test_code_that_stays_sync_and_gives_an_async_engine_away(tmp_path: Path, body: str) -> None:
    """It needs an engine of its own when what it calls fails with an async one, as the first run has said."""
    source = f"{ENGINE}def pick(e):\n    return e\ndef inner(e):\n    e.dispose()\ndef opened(e):\n    {body}\n"
    kept = "from app.m import engine, opened\ndef main():\n    opened(engine)\n"
    files = {"src/app/m.py": HEADER + source, "src/app/kept.py": HEADER + kept}
    write_files(tmp_path, {"pyproject.toml": '[tool.kwik-migrate]\nkeep_sync = ["app.kept"]\n'} | files)
    entries = [entry for _ in range(2) for entry in run(tmp_path)[0].entries]
    assert [(entry.code, entry.path.stem) for entry in entries] == [("CV020", "kept")] * (1 + (body != "made(e)"))
    assert {entry.fix for entry in entries} == {findings.OWN_SYNC}


def test_a_sync_test_that_gives_an_untyped_function_the_session(tmp_path: Path) -> None:
    """Its entry names each call that breaks: only what the function calls uses the session."""
    source = f"{ENGINE}class Loose:\n    def __init__(self, db):\n        self.db = db\n    def go(self):\n"
    source += "        return self.db.execute(1)\ndef use(session: Session):\n    return Loose(session).go()\n"
    test = (
        "import unittest\nfrom app.m import engine, use\nclass TestIt(unittest.TestCase):\n"
        "    def test_it(self):\n        with create_session(engine) as s:\n            use(s)\n"
    )
    files = {"src/app/m.py": HEADER + source, "tests/test_m.py": HEADER + test}
    write_files(tmp_path, {"pyproject.toml": ""} | files)
    analysis = analyse_(tmp_path)
    assert [entry.code for entry in analysis.entries] == ["CV054"]
    assert "app.m.use" in analysis.sync_tests["tests.test_m.TestIt.test_it"]


def test_a_converted_route_that_hands_on_an_async_generator(tmp_path: Path) -> None:
    """It was one before the run, so what it is given to reads it."""
    source = (
        "from fastapi.responses import StreamingResponse\nasync def rows(ctx):\n    yield 1\n"
        "@router.get('/')\ndef route(ctx: Context):\n    crud_users.get(entity_id=1, context=ctx)\n"
        "    return StreamingResponse(rows(ctx))\n"
    )
    write_files(tmp_path, {"pyproject.toml": "", "src/app/m.py": HEADER + source})
    result, entries = run(tmp_path)
    assert (len(result.sources), entries) == (1, [])


def test_a_function_with_an_async_engine_that_async_code_calls(tmp_path: Path) -> None:
    """It is converted with what it awaits, so there is nothing to say of it."""
    source = f"{TAKES_ENGINE}    own.dispose()\nasync def main():\n    close(engine)\n"
    write_files(tmp_path, {"pyproject.toml": "", "src/app/m.py": HEADER + source})
    result, entries = run(tmp_path)
    [text] = result.sources.values()
    assert ("    await own.dispose()\n" in text, "    await close(engine)\n" in text, entries) == (True, True, [])


def test_a_fixture_outside_the_tests(tmp_path: Path) -> None:
    """Its entry says what makes the tool follow it, and is gone once somebody has done either."""
    fixture = (
        "import pytest\n@pytest.fixture\ndef made_db(flag):\n    with create_session(eng) as s:\n        yield s\n"
    )
    files = {"src/app/plugin.py": HEADER + fixture}
    for name, settings in (("a", ""), ("b", 'async_roots = ["app.plugin:made_db"]'), ("c", 'tests_path = "src/app"')):
        root = tmp_path / name
        write_files(root, files | {"pyproject.toml": f"[tool.kwik-migrate]\n{settings}\n"})
        entries = [entry for entry in run(root)[0].entries if entry.code == "CV011"]
        assert [entry.fix for entry in entries] == [findings.ADD_FIXTURE] * (not settings)


SCRIPT = f"{LOAD}def script(s: Session):\n    load(1)\n    s.scalar(1)\n"


@pytest.mark.parametrize(
    ("source", "fix"),
    [
        (GENERATORS[0].source, findings.READ_IT),
        (f"{LOAD}def script():\n    load(1)\n    made(Session(eng), helper())\ndef helper():\n    ...\n", None),
        # What runs a coroutine there depends on what runs the code.
        (f"{SCRIPT}def main():\n    script(Session(eng))\n", RUN_IT.format(*NEW_RUNNER)),
        (f"{SCRIPT}{ROUTE}script(Session(eng))\n", findings.KEEP_VERSION),
        (f"{SCRIPT}async def main():\n    script(Session(eng))\n", findings.KEEP_VERSION),
        (
            (
                f"{SCRIPT}from kwik.bridge import call_sync\ndef hook():\n    script(Session(eng))\n"
                "async def main(s):\n    await call_sync(s, hook)\n"
            ),
            findings.BRIDGE,
        ),
    ],
)
def test_what_to_do_in_code_that_cannot_await(tmp_path: Path, source: str, fix: str | None) -> None:
    """An async generator is not awaited, and code that works on a sync session does not become a coroutine."""
    write_files(tmp_path, {"pyproject.toml": "", "src/app/m.py": HEADER + source})
    entries = [entry for entry in run(tmp_path)[0].entries if entry.code == "CV022"]
    assert [entry.fix for entry in entries] == ([] if fix is None else [fix])


def test_what_runs_a_coroutine_in_code_that_stays_sync(tmp_path: Path) -> None:
    """The runner of kwik does, so code that uses it as its entry says has none any more."""
    source = f"{LOAD}def main():\n    crud_users.get(entity_id=1, context=None)\n"
    settings = '[tool.kwik-migrate]\nkeep_sync = ["app.m:main"]\n'
    write_files(tmp_path, {"pyproject.toml": settings, "src/app/m.py": HEADER + source})
    [entry] = run(tmp_path)[0].entries
    assert (entry.code, entry.fix) == ("CV022", RUN_IT.format(*NEW_RUNNER))
    source = "from kwik.runner import AsyncRunner\nrunner = AsyncRunner(made)\ndef main():\n"
    source += "    runner.run(crud_users.get, entity_id=1, context=None)\n"
    write_files(tmp_path, {"src/app/m.py": HEADER + source})
    assert [run(tmp_path)[1] for _ in range(2)] == [[], []]


@pytest.mark.parametrize(
    "body", ["Session(engine)", "sqlalchemy.inspect(engine)", "engine.dispose()", "opened(engine)"]
)
def test_a_constructor_that_stays_sync_and_uses_an_async_engine(tmp_path: Path, body: str) -> None:
    """Each run says that it needs an engine of its own: nothing awaits there."""
    source = f"{ENGINE}def opened(e):\n    return create_session(e)\n"
    kept = f"from app.m import engine, opened\nclass Tool:\n    def __init__(self):\n        self.own = {body}\n"
    files = {"src/app/m.py": HEADER + source, "src/app/kept.py": HEADER + kept}
    write_files(tmp_path, {"pyproject.toml": '[tool.kwik-migrate]\nkeep_sync = ["app.kept"]\n'} | files)
    entries = [entry for _ in range(2) for entry in run(tmp_path)[0].entries]
    assert [(entry.code, entry.path.stem, entry.fix) for entry in entries] == [("CV030", "kept", findings.OWN_SYNC)] * 2


def test_a_function_that_only_something_unknown_gets(tmp_path: Path) -> None:
    """Its entry names its module too, as a setting for all functions of it, and goes with either."""
    source = f"{LOAD}made().add_job(load)\nHANDLERS = {{'a': load}}\n"
    root = 'async_roots = ["app.m"]'
    for name, settings in (("a", ""), ("b", root), ("c", 'async_roots = ["app.m:load"]')):
        write_files(tmp_path / name, {"src/app/m.py": HEADER + source})
        write_files(tmp_path / name, {"pyproject.toml": f"[tool.kwik-migrate]\n{settings}\n"})
        entries = [entry for _ in range(2) for entry in run(tmp_path / name)[0].entries]
        assert [entry.code for entry in entries if entry.code != "CV021"] == (
            [] if settings else ["CV022", "CV022", "CV011", "CV011"]
        )
        assert all(root in (entry.fix or "") for entry in entries)


@pytest.mark.parametrize("returns", ["Awaitable[int]", "'asyncio.Future[int]'", "Coroutine[None, None, int] | None"])
def test_a_plain_method_that_says_that_it_gives_something_to_await(tmp_path: Path, returns: str) -> None:
    """It is right in the place of a coroutine."""
    source = "from collections.abc import Awaitable, Coroutine\nclass Repo:\n    async def go(self):\n"
    source += "        return await crud_users.get(entity_id=1, context=None)\n"
    source += f"class Mine(Repo):\n    def go(self) -> {returns}:\n        return made().future\n"
    write_files(tmp_path, {"pyproject.toml": "", "src/app/m.py": HEADER + source})
    assert run(tmp_path)[1] == []


def test_a_lambda_whose_result_kwik_awaits(tmp_path: Path) -> None:
    """The coroutine that it gives is run, so there is nothing to correct in either run."""
    source = f"{LOAD}from kwik.database import after_commit\ndef go(s):\n    after_commit(s, lambda: load(1))\n"
    write_files(tmp_path, {"pyproject.toml": "", "src/app/m.py": HEADER + source})
    assert [run(tmp_path)[1] for _ in range(2)] == [[], []]


def test_the_coroutines_of_kwik_when_it_is_the_project(tmp_path: Path) -> None:
    """Only the table of its API tells of them that a conversion has made them coroutines."""
    source = "def forbid_privilege_escalation(roles):\n    ...\nforbid_privilege_escalation(1)  # CV022e CV010e\n"
    files = {"src/kwik/dependencies/permissions.py": source}
    write_files(tmp_path, {"pyproject.toml": ""} | files)
    assert [run(tmp_path)[1] for _ in range(2)] == [announced(files, 1), announced(files, 2)]
