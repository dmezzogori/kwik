"""Tests for the report of blocking calls that run in the event loop, and of handlers of events that make some."""

import re
from dataclasses import replace
from pathlib import Path

import pytest
from kwik_migrate.convert.callables import MAX_DEPTH
from kwik_migrate.convert.report_blocking import report
from kwik_migrate.report import Entry

from tests.conftest import write

from .conftest import analyse_, analyse_backwards, project
from .snippets import KWIK, LOAD, source_analysis

IMPORTS = (
    "import bcrypt, httpx, itertools, psycopg, redis, requests, signal, smtplib, socket, sqlite3, subprocess\n"
    "import threading, time, vendor\nfrom pathlib import Path\n"
    "from fastapi.responses import StreamingResponse\nfrom kwik.concurrency import run_blocking\n"
    "from kwik.database import after_commit\nimport typing\nfrom typing import Annotated, Any\n"
)
SHARED = "shared = redis.Redis()\nshared_db = psycopg.connect('x')\n"
KEPT = "import time\ndef job():\n    time.sleep(1)\nasync def later():\n    time.sleep(2)\n"
SLOW = "def slow(*args):\n    time.sleep(1)\n"
A = "async def a(x):\n    "
RUNS_SYNC = "from sqlalchemy.ext.asyncio import AsyncSession\nasync def a(s: AsyncSession):\n    await s.run_sync({})\n"
ON = "@event.listens_for(Session, 'x')\ndef on(s):\n    "
PROPERTY = (
    "class C:\n    @property\n    def p(self):\n        return 1\n"
    "    @p.setter\n    def p(self, v):\n        time.sleep(1)\n"
)
ROWS = "def rows():\n    yield open('f')\n"
REPORT = "class Report:\n    def __init__(self, given):\n        self.lines = [*given]\n"
CACHE = "class C:\n    r = None\n    def __init__(self):\n        self.r = redis.Redis()\n"


def entries_of(tmp_path: Path, source: str, *modules: str, **files: str) -> list[Entry]:
    """Return the entries for a module ``app.m``, with ``modules`` added to those that block."""
    analysis = source_analysis(tmp_path, IMPORTS + source, **{"kept": KEPT} | files)
    config = analysis.facts.config
    return report(analysis, replace(config, blocking_modules=(*config.blocking_modules, *modules)))


def line_of(entry: Entry) -> str:
    """Return the line of the source an entry points at."""
    return entry.path.read_text(encoding="utf-8").splitlines()[entry.line - 1].strip()


def targets(entries: list[Entry]) -> list[str]:
    """Return what each ``CV070`` says that blocks."""
    assert {entry.code for entry in entries} <= {"CV070"}
    return [entry.message.split("`")[1] for entry in entries]


def chains(entries: list[Entry]) -> list[str]:
    """Return the chain of each entry, without the module and what follows it."""
    return [
        entry.message.partition(": ")[2].partition(";")[0].replace("app.m.", "").replace("`", "") for entry in entries
    ]


# -- the four shapes -------------------------------------------------------------------------------------------


def test_chain_from_a_route_through_a_helper(tmp_path: Path) -> None:
    """A client that a sync helper calls is reported once, at the call, with the chain and where the thread goes."""
    helper = "def helper(key):\n    return redis.Redis().get(key)\n"
    source = f"{helper}@router.get('/')\nasync def route():\n    return helper('a')\n"
    [entry] = entries_of(tmp_path, source)
    assert (entry.code, entry.severity, entry.family) == ("CV070", "edit", "blocking")
    assert line_of(entry) == "return redis.Redis().get(key)"
    assert entry.message == "`redis.Redis.get` blocks the event loop: `app.m.route` -> `app.m.helper`"
    assert entry.fix == "`await run_blocking(helper, ...)` in `app.m.route`, with `kwik.concurrency.run_blocking`"


def test_blocking_function_of_kwik(tmp_path: Path) -> None:
    """A function that the API table marks as blocking is reported in the async function that calls it."""
    source = "from kwik.security import get_password_hash as h\nasync def route(p):\n    return h(p)\n"
    [entry] = entries_of(tmp_path, source)
    assert entry.message == "`kwik.security.get_password_hash` blocks the event loop: `app.m.route`"
    assert entry.fix == "`await run_blocking(h, ...)`, with `kwik.concurrency.run_blocking`"


def test_override_that_a_library_calls(tmp_path: Path) -> None:
    """The body of a method that a library calls counts as run by async code, and has to wait through the bridge."""
    source = "class H(Hook):\n    def run(self, url):\n        return requests.get(url)\n"
    entry, _ = entries_of(tmp_path, f"{source}class Other(H):\n    def run(self, url):\n        open(url)\n")
    message = "`requests.get` blocks the event loop: `app.m.H.run`; a library calls `app.m.H.run`"
    assert (entry.code, entry.message) == ("CV070", message)
    assert entry.fix == (
        "call the library through `await kwik.bridge.call_sync(session, library_call, ...)`, and use "
        "`kwik.bridge.wait(run_blocking(requests.get, ...))` in `app.m.H.run`, with `kwik.concurrency.run_blocking`"
    )


def test_event_handler(tmp_path: Path) -> None:
    """A handler of an event of SQLAlchemy that opens a file has its own code, and the call has no other entry."""
    source = "@event.listens_for(Session, 'after_flush')\ndef on_flush(session, context):\n    open('log')\n"
    [entry] = entries_of(tmp_path, source)
    assert (entry.code, entry.severity, entry.family) == ("CV071", "edit", "blocking")
    assert line_of(entry) == "def on_flush(session, context):"
    assert "`app.m.on_flush` is a handler" in entry.message
    assert entry.message.endswith(f"calls `open` (line {entry.line + 1})")
    assert (entry.fix or "").startswith(
        "take it out of the handler: `kwik.database.after_commit(session, fn, ...)`, called in async code before the c"
    )


# -- which calls block -----------------------------------------------------------------------------------------


@pytest.mark.parametrize(
    ("body", "expected"),
    [
        ("from time import sleep as s\n    s(1)", ["time.sleep"]),
        ("subprocess.run(x)", ["subprocess.run"]),
        ("from redis.client import Redis\n    Redis().get(x)", ["redis.client.Redis.get"]),
        (
            "requests.sessions.Session().get(x)\n    requests.api.get(x)",
            ["requests.sessions.Session.get", "requests.api.get"],
        ),
        ("bcrypt.hashpw(x, bcrypt.gensalt()).decode()", ["bcrypt.hashpw"]),
        (
            "from passlib.context import CryptContext\n    CryptContext().verify(x, x)",
            ["passlib.context.CryptContext.verify"],
        ),
        ("socket.gethostname()\n    socket.getaddrinfo(x, 1)", ["socket.getaddrinfo"]),
        ("s = socket.socket()\n    s.settimeout(1)\n    s.connect(x)", ["socket.socket.connect"]),
        ("import urllib.request as u\n    u.urlopen(u.Request(x)).read()", ["urllib.request.urlopen"]),
        ("httpx.get(x)\n    httpx.Timeout(1)", ["httpx.get"]),
        ("Path(x).read_text()\n    Path(x).exists()", ["pathlib.Path.read_text"]),
        ("p = Path(x).resolve().parent / 'f'\n    p.write_bytes(x)", ["pathlib.Path.write_bytes"]),
        ("psycopg.connect(x)", ["psycopg.connect"]),
        ("c = shared_db.cursor()\n    c.execute(x)\n    c.fetchall()", ["psycopg.Cursor.execute"]),
        ("with shared_db.transaction():\n        pass", ["psycopg.Connection.transaction"]),
        ("psycopg.Connection.connect(x)", ["psycopg.Connection.connect"]),
        ("await psycopg.AsyncConnection.connect(x)", []),
        (
            "import psycopg2.extras as e\n    e.execute_values(x, x, x)\n    e.Json(x)",
            ["psycopg2.extras.execute_values"],
        ),
        ("import anyio\n    anyio.Path(x).read_text()", []),
        # The parts of a name count as a whole, and a definition of the project or a variable has the name otherwise.
        ("import requests_mock\n    requests_mock.get(x)", []),
        ("open = made()\n    open(x)", []),
        ("[time.sleep(1) for time in x]", []),
        # An error, a response and the options of a client do no I/O.
        ("raise requests.HTTPError(x)", []),
        ("requests.get(x).json()", ["requests.get"]),
        ("s = requests.Session()\n    s.headers.update(x)\n    s.post(x)", ["requests.Session.post"]),
        ("p = subprocess.Popen(x)\n    p.poll()\n    p.wait()", ["subprocess.Popen", "subprocess.Popen.wait"]),
        ("p = redis.Redis().pipeline()\n    p.set(x, 1)\n    p.execute()", ["redis.Redis.pipeline.execute"]),
        ("p = shared.pipeline()\n    p.execute()", ["redis.Redis.pipeline.execute"]),
        ("with httpx.Client() as c:\n        c.get(x)", ["httpx.Client.get"]),
        # A local annotation is not evaluated.
        ("y: made(open(x)) = 1", []),
        ("shared.get_encoder()\n    shared.lock(x)", []),
        ("with shared.lock(x):\n        pass", ["redis.Redis.lock"]),
        ("lock = shared.lock(x)\n    with lock:\n        pass", ["redis.Redis.lock"]),
        ("lock = shared.lock(x)\n    lock.acquire()", ["redis.Redis.lock.acquire"]),
        ("from passlib.hash import bcrypt as b\n    b.identify(x)\n    b.using(rounds=1)", []),
        ("from passlib.hash import bcrypt as b\n    b.using(rounds=1).hash(x)", ["passlib.hash.bcrypt.hash"]),
        ("s = smtplib.SMTP()\n    s.has_extn(x)\n    s.close()", []),
        ("with httpx.stream('GET', x) as r:\n        r.headers.get(x)", ["httpx.stream"]),
        # One expression that makes a client and uses it is one call.
        ("smtplib.SMTP(x).send_message(x)", ["smtplib.SMTP.send_message"]),
        ("s = smtplib.SMTP(x)\n    s.send_message(x)", ["smtplib.SMTP", "smtplib.SMTP.send_message"]),
        ("return requests.get(x), requests.get(x)", ["requests.get", "requests.get"]),
        # The async client of the same library, and what is awaited.
        ("import redis.asyncio as r\n    await r.Redis().get(x)", []),
        ("async with httpx.AsyncClient() as c:\n        await c.get(x)", []),
    ],
)
def test_calls_that_block(tmp_path: Path, body: str, expected: list[str]) -> None:
    """A call blocks by the name of what it calls, whatever name the module has for it."""
    assert targets(entries_of(tmp_path, f"{SHARED}{A}{body}\n")) == expected


@pytest.mark.parametrize(
    "source",
    [
        "r = redis.Redis()\n" + A + "r.get(x)\n",
        "r = redis.from_url('x')\n" + A + "r.get(x)\n",
        "r = None\ndef init():\n    global r\n    r = redis.Redis()\n" + A + "r.get(x)\n",
        A + "with redis.Redis() as r:\n        r.get(x)\n",
        A + "(r := redis.Redis()).get(x)\n",
        A + "r = redis.Redis() if x else None\n    r.get(x)\n",
        A + "r = await run_blocking(redis.Redis)\n    r.get(x)\n",
        "def make():\n    return redis.Redis()\n" + A + "make().get(x)\n",
        "def make() -> redis.Redis:\n    return made()\n" + A + "r = make()\n    r.get(x)\n",
        "@contextmanager\ndef cm():\n    yield redis.Redis()\n" + A + "with cm() as r:\n        r.get(x)\n",
        "async def a(r: 'redis.Redis | None'):\n    r.get(1)\n",
        "def dep():\n    yield redis.Redis()\nasync def a(r=Depends(dep)):\n    r.get(1)\n",
        CACHE + "async def a(c: C):\n    c.r.get(1)\n",
        "class C:\n    @property\n    def r(self):\n        return redis.Redis()\nasync def a(c: C):\n    c.r.get(1)\n",
        "class C(redis.Redis):\n    pass\nasync def a(c: C):\n    c.get(1)\n",
        "class C(redis.Redis):\n    async def a(self):\n        super().get(1)\n",
        "class C(redis.Redis):\n    pass\nasync def a(c=Depends(C)):\n    c.get(1)\n",
        "class C(redis.Redis):\n    pass\nasync def b():\n    await a(C())\nasync def a(c):\n    c.get(1)\n",
        "def init(app):\n    app.state.r = redis.Redis()\nasync def a(request):\n    request.app.state.r.get(1)\n",
        "async def b():\n    await a(redis.Redis())\nasync def a(r):\n    r.get(1)\n",
        "def f() -> redis.Redis:\n    return made()\nasync def b():\n    await a(f())\nasync def a(r):\n    r.get(1)\n",
        "from app.clients import r\n" + A + "r.get(x)\n",
        "def dep():\n    return redis.Redis()\nasync def a(r: Annotated[object, Depends(dep)]):\n    r.get(1)\n",
        "def dep():\n    return redis.Redis()\nR = Annotated[Any, Depends(dep)]\nasync def a(r: R):\n    r.get(1)\n",
        (
            "class P(typing.Protocol):\n    def get(self): ...\ndef dep() -> P:\n    return redis.Redis()\n"
            "async def a(r: P = Depends(dep)):\n    r.get(1)\n"
        ),
        # A value may be made from itself.
        A + "r = x\n    r = r or redis.Redis()\n    r.get(1)\n",
    ],
)
def test_client_wherever_it_was_made(tmp_path: Path, source: str) -> None:
    """The method of a client is reported wherever the client comes from, and making one is not."""
    [entry] = entries_of(tmp_path, source, clients="import redis\nr = redis.Redis()\n")
    assert (targets([entry]), chains([entry])[0].rpartition(".")[2]) == (["redis.Redis.get"], "a")


@pytest.mark.parametrize(
    "source",
    [
        "class Other:\n    def get(self, x):\n        return x\nasync def a(o: Other):\n    o.get(1)\n",
        "async def a(o, d: dict):\n    o.get(1)\n    d.get(1)\n",
        "class C(redis.Redis):\n    def get(self, x):\n        return x\nasync def a(c: C):\n    c.get(1)\n",
        "class C(redis.Redis):\n    def get(self, x):\n        return x\nasync def a(c=Depends(C)):\n    c.get(1)\n",
        "import redis.asyncio as r\ndef dep():\n    return r.Redis()\nasync def a(c=Depends(dep)):\n    c.get(1)\n",
        "def init(app):\n    app.state.r = redis.Redis()\nasync def a(request):\n    request.app.state.other.get(1)\n",
        "def init(app):\n    app.state.r = redis.Redis()\nasync def a(other):\n    other.r.get(1)\n",
        "def init(app):\n    app.other.r = redis.Redis()\nasync def a(request):\n    request.app.state.r.get(1)\n",
        "r = redis.Redis()\nasync def a(rs):\n    return [r.get(1) for r in rs]\n",
    ],
)
def test_method_that_only_has_the_same_name(tmp_path: Path, source: str) -> None:
    """An object that is not known to be a client is not reported because of the name of its method."""
    assert entries_of(tmp_path, source) == []


@pytest.mark.parametrize("count", [30, 200])
def test_long_chains_of_callers(tmp_path: Path, count: int) -> None:
    """What a function gets is followed through the callers of its callers as far as that is safe."""
    steps = "".join(f"def f{number}(x):\n    f{number - 1}(x)\n" for number in range(1, count))
    start = f"{A}f{count - 1}(requests.Session())\n"
    chain = entries_of(tmp_path / "a", f"def f0(x):\n    x.get(1)\n{steps}{start}")
    assert targets(chain) == ["requests.Session.get"] * (count <= MAX_DEPTH)
    circle = entries_of(tmp_path / "b", f"def f0(x):\n    x.get(1)\n    f{count - 1}(x)\n{steps}{start}")
    assert targets(circle) == targets(chain)


@pytest.mark.parametrize(
    ("body", "expected"),
    [
        ("vendor.fetch(x)", ["vendor.fetch"]),
        ("vendor.Client(x)", ["vendor.Client"]),
        ("vendor.Client(x).messages.create()", ["vendor.Client.messages.create"]),
        ("shared.put(x)", ["vendor.connect.put"]),
        ("shared.put(x).decode()", ["vendor.connect.put"]),
        ("await vendor.fetch(x)", []),
        ("await asyncio.gather(vendor.fetch(1), vendor.fetch(2))", []),
        ("asyncio.create_task(vendor.fetch(1))", []),
        ("x.create_task(vendor.fetch(1))", []),
        ("async with vendor.Client() as c:\n        c.build(x)", []),
        ("Own().data.get(x)\n    Own().fetch(x)", ["vendor.Base.fetch"]),
        ("vendor.AsyncClient(x)", []),
        ("vendor.aio.fetch(x)", []),
        ("vendor.asyncore.fetch(x)", ["vendor.asyncore.fetch"]),
        ("raise vendor.ApiError(x)", []),
        # A function of the project blocks as a whole, unless it is async: the calls in it are not reported.
        ("crunch(x)", ["app.native.crunch"]),
        ("Big()", ["app.native.Big.__init__"]),
        ("Small()", []),
        ("y = later()\n    await y", []),
        ("y = asyncio.to_thread(crunch, x)\n    await y", []),
        ("await run_blocking(crunch, x)", []),
        # A name that is given to say more than the default does for its module.
        ("socket.gethostname()", ["socket.gethostname"]),
        ("httpx.Timeout(1)\n    httpx.Limits(1)", []),
        ("vendor.fetch(x).headers.get(1)\n    shared.headers.update(x)", ["vendor.fetch"]),
    ],
)
def test_modules_of_the_configuration(tmp_path: Path, body: str, expected: list[str]) -> None:
    """Everything that a module of the setting has counts, but for errors and for what is async."""
    native = (
        "import time\ndef crunch(x):\n    time.sleep(1)\n    return inner(x)\ndef inner(x):\n    return x\n"
        "class Big:\n    def __init__(self):\n        time.sleep(1)\n"
        "class Small:\n    pass\nasync def later():\n    pass\n"
    )
    own = "class Own(vendor.Base):\n    def __init__(self):\n        self.data = {}\n"
    source = f"from app.native import Big, Small, crunch, later\nshared = vendor.connect()\n{own}{A}{body}\n"
    names = ("vendor", "vendor.asyncore", "app.native", "socket.gethostname", "httpx")
    assert targets(entries_of(tmp_path, source, *names, native=native)) == expected


# -- what runs in the event loop -------------------------------------------------------------------------------


@pytest.mark.parametrize(
    ("source", "expected"),
    [
        (SLOW + A + "slow()\n", ["a -> slow"]),
        # A route and a dependency that stay ``def`` have a thread, and what is not called runs nowhere.
        ("@router.get('/')\ndef route():\n    time.sleep(1)\n", []),
        (SLOW + "@router.get('/')\nasync def route(x=Depends(slow)):\n    pass\n", []),
        (SLOW, []),
        ("time.sleep(1)\n", []),
        # A function that is converted is async as well.
        (
            f"@router.get('/')\ndef route():\n    time.sleep(1)\n    return {KWIK}\n",
            ["route"],
        ),
        ("@router.get('/')\ndef route():\n    time.sleep(1)\nasync def a():\n    route()\n", ["a -> route"]),
        # A function that ``keep_sync`` keeps runs where it is called.
        ("from app.kept import job\n" + A + "job()\n", ["a -> app.kept.job"]),
        # An ``async def`` of such a module is no start; what async code calls in it is followed.
        ("from app.kept import later\n" + A + "await later()\n", ["a -> app.kept.later"]),
        # The shortest chain, the first by name.
        (SLOW + "def c():\n    slow()\ndef b():\n    slow()\n" + A + "c(); b()\n", ["a -> b -> slow"]),
        (SLOW + "def b():\n    slow()\n" + A + "b()\nasync def z():\n    slow()\n", ["z -> slow"]),
        # A cycle ends.
        ("def b():\n    c()\ndef c():\n    b()\n    time.sleep(1)\n" + A + "b()\n", ["a -> b -> c"]),
        # Without a call in the source.
        (
            "class C:\n    @property\n    def p(self):\n        time.sleep(1)\nasync def a(c: C):\n    c.p\n",
            ["a -> C.p"],
        ),
        ("class C:\n    def __init__(self):\n        time.sleep(1)\n" + A + "C()\n", ["a -> C.__init__"]),
        (SLOW + A + "sorted(x, key=slow)\n", ["a -> slow"]),
        (SLOW + A + "x.append(slow)\n", []),
        # In another thread.
        (SLOW + A + "await run_blocking(slow)\n    await asyncio.to_thread(slow)\n    x.submit(slow)\n", []),
        (
            SLOW
            + A
            + "await run_blocking(lambda: slow())\n    await asyncio.to_thread(partial(lambda: time.sleep(1)))\n",
            [],
        ),
        (A + "f = lambda: time.sleep(1)\n    threading.Thread(target=f).start()\n    after_commit(x, f)\n", []),
        (A + "x.add_task(lambda: time.sleep(1))\n", []),
        (A + "await run_blocking(list, (requests.get(u) for u in x))\n", []),
        (A + "await run_blocking(print, requests.get(x))\n", ["a"]),
        (SLOW + A + "await run_blocking(list, map(slow, x))\n    await run_blocking(set, map(open, x))\n", []),
        (SLOW + A + "await run_blocking(print, list(map(slow, x)))\n", ["a -> slow"]),
        ("import json\n" + A + "await run_blocking(print, json.dumps(x, default=lambda y: open(y)))\n", ["a"]),
        (SLOW + A + "x.run_in_executor(None, slow)\n    x.run_in_executor(None, lambda: slow())\n", []),
        # A lambda runs where what calls it is known to run it.
        (
            A + "made(lambda: time.sleep(1))\n    x.append(lambda: time.sleep(1))\n    return lambda: time.sleep(1)\n",
            [],
        ),
        (SLOW + A + "made(lambda: slow())\n", []),
        (A + "f = lambda: time.sleep(1)\n    f()\n", ["a"]),
        (A + "sorted(x, key=lambda y: time.sleep(1))\n", ["a"]),
        (A + "made(time.sleep(1) for _ in x)\n", ["a"]),
        (A + "f = lambda: time.sleep(1)\n    await run_blocking(f)\n    f()\n", ["a"]),
        (A + "sorted(x, key=lambda y: map(requests.get, y))\n", ["a"]),
        # So does a function of a library that is given by name.
        (A + "map(requests.get, x)\n    sorted(x, key=partial(socket.gethostbyname))\n", ["a", "a"]),
        (A + "made(requests.get)\n    await run_blocking(requests.get, x)\n    x.submit(requests.get)\n", []),
        # What runs at the exit, or when an object goes, is not in the loop.
        (SLOW + A + "import atexit, weakref\n    atexit.register(slow)\n    weakref.finalize(x, lambda: slow())\n", []),
        # A plain generator that a response or a thread reads.
        (ROWS + A + "return StreamingResponse(rows())\n", []),
        (ROWS + A + "r = rows()\n    return StreamingResponse(content=r)\n", []),
        (ROWS + A + "await run_blocking(list, rows())\n", []),
        (ROWS + A + "return made(rows())\n", ["a -> rows"]),
        ("def rows():\n    return open('f')\n" + A + "return StreamingResponse(rows())\n", ["a -> rows"]),
        (ROWS + A + "return StreamingResponse(wrap(map(str, rows())))\n", []),
        (ROWS + "def each(r):\n    yield from r\n" + A + "return StreamingResponse(each(rows()))\n", []),
        (ROWS + A + "return StreamingResponse(list(rows()))\n", ["a -> rows"]),
        (ROWS + A + "return StreamingResponse(','.join(rows()))\n", ["a -> rows"]),
        (ROWS + "def each(r):\n    return [*r]\n" + A + "return StreamingResponse(each(rows()))\n", ["a -> rows"]),
        # What is read before a thread gets the result is read in the event loop.
        (ROWS + A + "await run_blocking(print, next(rows()))\n", ["a -> rows"]),
        (ROWS + A + "await run_blocking(print, bytes(rows()))\n", ["a -> rows"]),
        (ROWS + A + "await run_blocking(print, frozenset(rows()))\n", ["a -> rows"]),
        (ROWS + "import collections\n" + A + "x.add_task(print, collections.deque(rows()))\n", ["a -> rows"]),
        (SLOW + A + "await run_blocking(print, next(map(slow, x)))\n", ["a -> slow"]),
        (ROWS + REPORT + A + "x.add_task(print, Report(rows()))\n", ["a -> rows"]),
        (ROWS + REPORT + A + "await run_blocking(Report, rows())\n", []),
        (ROWS + A + "await run_blocking(lambda: next(rows(), None))\n", []),
        (SLOW + A + "await run_blocking(lambda: next((slow(u) for u in x), None))\n", []),
        (A + "await run_blocking(lambda: next(redis.Redis().sscan_iter(x), None))\n", []),
        # One of two definitions.
        ("if made():\n    async def a():\n        time.sleep(1)\nelse:\n    def a():\n        time.sleep(1)\n", ["a"]),
        # ``run_sync`` runs its function in the event loop.
        (SLOW + RUNS_SYNC.format("slow"), ["a -> slow"]),
        (RUNS_SYNC.format("lambda s: open('f')"), ["a"]),
        # The getter and the setter of a property are one.
        (PROPERTY + "async def a(c: C):\n    c.p\n", ["a -> C.p"]),
        (PROPERTY + "async def a(c: C):\n    c.p = 1\n", ["a -> C.p"]),
        (
            (RUNS_SYNC.format("b") + "def b(c: sqlalchemy.Connection):\n    open('f')\n"),
            [],
        ),
        # A task of Celery has a process, unless async code runs it itself.
        ("import celery\n@celery.shared_task\ndef t():\n    time.sleep(1)\n" + A + "t.delay()\n", []),
        ("import celery\n@celery.shared_task\ndef t():\n    time.sleep(1)\n" + A + "t()\n", ["a -> t"]),
        (
            "import celery\n@celery.shared_task\ndef t():\n    async def b():\n        open(1)\n    asyncio.run(b())\n",
            [],
        ),
    ],
)
def test_what_runs_in_the_event_loop(tmp_path: Path, source: str, expected: list[str]) -> None:
    """Each blocking call that async code runs in its own thread is reported with the shortest chain to it."""
    entries = entries_of(tmp_path, source)
    assert {entry.code for entry in entries} <= {"CV070"}
    assert chains(entries) == expected


@pytest.mark.parametrize(
    "call",
    [
        *("sorted(x, key=vendor.f)", "min(x, key=vendor.f)", "x.sort(key=vendor.f)", "json.dumps(x, default=vendor.f)"),
        *("map(vendor.f, x)", "functools.reduce(vendor.f, x)", "itertools.starmap(vendor.f, x)", "iter(vendor.f, 1)"),
        *("re.sub(x, vendor.f, x)", "itertools.groupby(x, vendor.f)", "itertools.accumulate(x, func=vendor.f)"),
        *("x.call_soon(vendor.f)", "x.call_later(1, vendor.f)", "signal.signal(1, vendor.f)"),
        *("collections.defaultdict(vendor.f)", "dataclasses.field(default_factory=vendor.f)"),
        *("json.loads(x, object_hook=vendor.f)", "json.loads(x, object_pairs_hook=vendor.f)"),
        *("json.load(x, object_hook=dict, parse_float=vendor.f)", "json.loads(x, parse_int=vendor.f)"),
        *("json.loads(x, parse_constant=vendor.f)", "x.call_soon(callback=vendor.f)"),
        *("sqlalchemy.Column(vendor.TYPE, default=vendor.f)", "event.listen(x, 'x', fn=vendor.f)"),
    ],
)
def test_function_and_data_that_a_call_gets(tmp_path: Path, call: str) -> None:
    """Of the names that a call gets, only the one of the function that it runs is reported."""
    source = "import collections, dataclasses, json, re\nasync def a(x, df: vendor.Frame):\n    "
    [entry] = entries_of(tmp_path, f"{source}{call}\n", "vendor")
    assert "`vendor.f`" in entry.message
    data = call.replace("vendor.f", "str").replace("(x", "(df.rows").replace("1", "vendor.ONE")
    data += "\n    iter(df.rows)\n    json.loads(vendor.TEXT)\n    min(x, default=vendor.ONE)\n"
    assert entries_of(tmp_path, f"{source}{data}    sqlalchemy.select(vendor.table)\n", "vendor") == []


BOTH = (
    "import inspect\ndef deco(fn):\n    if inspect.iscoroutinefunction(fn):\n        async def outer():\n"
    "            return await fn()\n        return outer\n    def inner():\n        time.sleep(1)\n"
    "        return fn()\n    return inner\n"
)
THREAD = "def deco(fn):\n    async def w(*p):\n        return {}\n    return w\n"
CALLED = "@deco\ndef slow():\n    time.sleep(1)\nasync def a():\n    slow()\n"
AWAITED = CALLED.replace("    slow()", "    await slow()")
LATER = CALLED.replace("    slow()", "    await asyncio.gather(slow(), slow())")
CALLS = "async def a():\n    await slow()\n"
ONE = "def deco(fn):\n    def inner():\n        time.sleep(1)\n        return fn()\n    return inner\n"


@pytest.mark.parametrize(
    ("source", "expected"),
    [
        (ONE + "@deco\nasync def a():\n    pass\n", ["a -> deco.<locals>.inner"]),
        (BOTH + "@deco\nasync def a():\n    pass\n", []),
        (BOTH + "@deco\ndef b():\n    pass\nasync def a():\n    b()\n", ["a -> b -> deco.<locals>.inner"]),
        # The wrapper decides where the function runs.
        (THREAD.format("await asyncio.to_thread(fn, *p)") + AWAITED, []),
        (THREAD.format("await run_blocking(lambda: fn(*p))") + AWAITED, []),
        (THREAD.format("await asyncio.get_running_loop().run_in_executor(None, partial(fn, *p))") + AWAITED, []),
        (THREAD.format("fn(*p)") + AWAITED, ["a -> slow"]),
        (THREAD.format("await made(fn, *p)") + AWAITED, []),
        ("def deco(fn):\n    def w():\n        threading.Thread(target=fn).start()\n    return w\n" + CALLED, []),
        (
            (
                "def deco(fn):\n    async def w():\n        def run():\n            return fn()\n"
                "        return await run_blocking(run)\n    return w\n" + AWAITED
            ),
            [],
        ),
        (
            (
                "def deco(fn):\n    async def w():\n        def run():\n            return fn()\n"
                "        return run()\n    return w\n" + AWAITED
            ),
            ["a -> slow"],
        ),
        (
            "def deco(fn):\n    async def w():\n        time.sleep(1)\n        await run_blocking(fn)\n    return w\n"
            + AWAITED,
            ["deco.<locals>.w"],
        ),
        ("from asgiref.sync import sync_to_async as deco\n" + AWAITED, []),
        (
            "from asgiref.sync import sync_to_async as deco\n"
            + CALLED.replace("slow()\n", "x = slow()\n    await x\n"),
            [],
        ),
        ("from asgiref.sync import sync_to_async as deco\n" + LATER, []),
        (
            THREAD.format("await asyncio.to_thread(fn, *p)")
            + "@deco\ndef slow():\n    b()\ndef b():\n    open(1)\n"
            + CALLS,
            [],
        ),
        (
            THREAD.format("await run_blocking(fn)")
            + BOTH.replace("def deco", "def both")
            + "@both\nasync def a():\n    open(1)\n",
            ["a"],
        ),
        (
            (
                "import inspect\ndef deco(fn):\n    if inspect.iscoroutinefunction(fn):\n        async def own():\n"
                "            return await fn()\n        return own\n    async def w():\n"
                "        await run_blocking(fn)\n"
                "    return w\n@deco\nasync def a():\n    time.sleep(1)\n"
            ),
            ["a"],
        ),
        (
            "def deco(fn):\n    def w():\n        threading.Thread(target=partial(fn, 1)).start()\n    return w\n"
            + CALLED,
            [],
        ),
        (
            (
                "def deco(fn):\n    async def w():\n        def run(fn):\n            fn()\n        run(print)\n"
                "        await run_blocking(fn)\n    return w\n" + AWAITED
            ),
            [],
        ),
        # A cache runs the function where it is called.
        ("deco = functools.lru_cache\n" + AWAITED.replace("@deco", "@functools.lru_cache"), ["a -> slow"]),
        # Of a decorator that is not known, a call that is awaited says that it does something else.
        ("from vendor import deco\n" + AWAITED, []),
        ("from vendor import deco\n" + LATER, []),
        ("from vendor import deco\n" + CALLED, ["a -> slow"]),
    ],
)
def test_wrappers_of_decorators(tmp_path: Path, source: str, expected: list[str]) -> None:
    """The wrapper of a decorator runs with the function, but for the variant of the other kind of function."""
    assert chains(entries_of(tmp_path, source)) == expected


@pytest.mark.parametrize(
    ("source", "expected"),
    [
        (
            "class H(Hook):\n    def run(self):\n        self._load()\n    def _load(self):\n        open('f')\n",
            ["H.run -> H._load"],
        ),
        (SLOW + "class H(Hook):\n    def run(self):\n        slow()\n", ["H.run -> slow"]),
        ("class H(Hook):\n    def __init__(self):\n        open('f')\n", []),
        ("class H(Hook):\n    async def run(self):\n        open('f')\n", ["H.run"]),
        ("class H(Hook):\n    def run(self):\n        go()\nasync def go():\n    open('f')\n", ["go"]),
        ("from app.kept import later\nclass H(Hook):\n    def run(self):\n        later()\n", []),
        ("class H:\n    def run(self):\n        open('f')\n", []),
        ("class H(threading.Thread):\n    def run(self):\n        open('f')\n", []),
        # The class of a client that blocks runs where it is called.
        ("class H(httpx.Client):\n    def run(self):\n        self.get(1)\n", []),
        (
            "class H(httpx.Client):\n    def run(self):\n        self.get(1)\nasync def a(h: H):\n    h.run()\n",
            ["a -> H.run"],
        ),
        ("class H(httpx.BaseTransport):\n    def handle_request(self, r):\n        open('f')\n", []),
        ("class H(httpx.HTTPTransport):\n    def handle_request(self, r):\n        open('f')\n", []),
        ("class H(Path):\n    def load(self):\n        return self.read_text()\n", []),
        ("from redis.client import Redis\nclass H(Redis):\n    def run(self):\n        self.get(1)\n", []),
        ("import abc\nclass H(threading.Thread, abc.ABC):\n    def run(self):\n        open('f')\n", []),
        ("class H(threading.Thread, Hook):\n    def run(self):\n        open('f')\n", ["H.run"]),
        ("import unittest\nclass H(unittest.TestCase):\n    def test_a(self):\n        open('f')\n", []),
        (
            "import contextlib as c\nclass H(c.AbstractContextManager):\n    def __exit__(self):\n        open(1)\n",
            [],
        ),
        (
            (
                "import unittest\nclass B(Hook):\n    def test_a(self):\n        open('f')\n"
                "class T(B, unittest.TestCase):\n    pass\n"
            ),
            [],
        ),
        # Async code that is seen goes first, although its chain is longer.
        ("class H(Hook):\n    def run(self):\n        open('f')\nasync def a():\n    H().run()\n", ["a -> H.run"]),
    ],
)
def test_methods_that_a_library_calls(tmp_path: Path, source: str, expected: list[str]) -> None:
    """A method in the place of one of a library counts as run by async code, where the library may do that."""
    assert chains(entries_of(tmp_path, source)) == expected


def test_method_that_async_code_and_a_library_call(tmp_path: Path) -> None:
    """The entry says that a library calls a function of the chain too."""
    [entry] = entries_of(
        tmp_path, "class H(Hook):\n    def run(self):\n        open('f')\nasync def a():\n    H().run()\n"
    )
    assert entry.message == "`open` blocks the event loop: `app.m.a` -> `app.m.H.run`; a library calls `app.m.H.run`"


@pytest.mark.parametrize(
    "source",
    [
        "class H(Hook):\n    def _x(self):\n        open('f')\n",
        "class H(made()):\n    def _x(self):\n        open('f')\n",
    ],
)
def test_method_that_a_library_may_call(tmp_path: Path, source: str) -> None:
    """A private method that nothing calls, or one of a class with a base that is not known, is only a guess."""
    for name in ("_x", "x", "__call__"):
        [entry] = entries_of(tmp_path, source.replace("_x", name))
        verb = "may call" if name == "_x" or "made()" in source else "calls"
        assert entry.message.endswith(f"; a library {verb} `app.m.H.{name}`")


def test_override_of_a_module_that_stays_sync(tmp_path: Path) -> None:
    """What ``keep_sync`` keeps counts only when async code calls it."""
    hook = "class H(Hook):\n    def run(self):\n        open('f')\n"
    handler = "@event.listens_for(Session, 'x')\ndef on(s):\n    open('f')\n"
    assert entries_of(tmp_path, "", kept=hook + handler) == []


CLIENTS = (
    "class Base:\n    def headers(self):\n        return self._token()\n    def _token(self): ...\n"
    "class Slow(Base):\n    def _token(self):\n        return requests.get(1)\n"
    "class Fast(Base):\n    async def _token(self):\n        await asyncio.sleep(0)\n"
)
"""Two classes with a method each that one of their base calls on the object."""
WAY = "a -> Base.headers -> Base._token -> Slow._token"
HOLDS_ONE = (
    "class H:\n    def __init__(self, x):\n        self.c = Fast()\n        if x:\n            self.c = Slow()\n"
)


@pytest.mark.parametrize(
    ("source", "expected"),
    [
        (f"{A}await Fast().headers()\n", []),
        (f"{A}c = Fast()\n    await c.headers()\n", []),
        ("async def a(c: Fast):\n    await c.headers()\n", []),
        (f"{A}Slow().headers()\n", [WAY]),
        ("async def a(c: Base):\n    c.headers()\n", [WAY]),
        (f"{A}x.headers()\nasync def b():\n    await a(Slow())\n", [WAY]),
        (f"async def b():\n    await Fast().headers()\n{A}Slow().headers()\n", [WAY]),
        (
            f"{HOLDS_ONE}    def go(self):\n        self.c.headers()\n{A}H(x).go()\n",
            [WAY.replace("a ->", "a -> H.go ->")],
        ),
        # In a function inside a method, through ``super()``, and in the constructor.
        (
            (
                "class In(Fast):\n    def go(self):\n        def inner():\n            return self.headers()\n"
                f"        return inner()\n{A}await In().go()\n"
            ),
            [],
        ),
        (
            f"class Own(Slow):\n    def _token(self):\n        return super()._token()\n{A}Own()._token()\n",
            ["a -> Own._token -> Slow._token"],
        ),
        (
            f"class New(Slow):\n    def __init__(self):\n        self.headers()\n{A}New()\n",
            [WAY.replace("a ->", "a -> New.__init__ ->")],
        ),
        # The method of the base has another one in its place for each object there is.
        (f"class Off(Slow):\n    def _token(self): ...\n{A}Off().headers()\n", []),
    ],
)
def test_method_of_another_class_with_the_same_base(tmp_path: Path, source: str, expected: list[str]) -> None:
    """What a method calls on its own object is the method of the class that the object is known to be of."""
    assert chains(entries_of(tmp_path, f"{CLIENTS}{source}")) == expected


def test_who_else_gets_to_a_method(tmp_path: Path) -> None:
    """Only what runs it for an object of its class is named."""
    source = f"{A}Slow().headers()\nasync def b():\n    Slow().headers()\nasync def c():\n    await Fast().headers()\n"
    [entry] = entries_of(tmp_path, f"{CLIENTS}{source}")
    assert entry.message.endswith("; also from `app.m.b`")


def test_async_def_of_a_module_that_stays_sync(tmp_path: Path) -> None:
    """An ``async def`` of such a module is neither a start nor named, also when a route calls the same function."""
    kept = SLOW + "async def go():\n    slow()\nasync def other():\n    slow()\n"
    assert entries_of(tmp_path, "", kept="import time\n" + kept) == []
    [entry] = entries_of(tmp_path, f"from app.kept import slow\n{A}slow()\n", kept="import time\n" + kept)
    assert entry.message == "`time.sleep` blocks the event loop: `app.m.a` -> `app.kept.slow`"


SCOPE = "from contextlib import asynccontextmanager\n@asynccontextmanager\nasync def scope():\n    yield "
CACHED = "@functools.lru_cache\ndef svc():\n    return Svc()\n"
SERVICE = "class Svc:\n    def go(self):\n        time.sleep(1)\n"


@pytest.mark.parametrize(
    "source",
    [
        "@functools.lru_cache\ndef svc() -> Svc:\n    return made()\n" + A + "svc().go()\n",
        CACHED + A + "svc().go()\n",
        CACHED + "async def a(s=Depends(svc)):\n    s.go()\n",
        CACHED + "async def a(s: Annotated[Any, Depends(svc)]):\n    s.go()\n",
        "def init(app):\n    app.state.svc = Svc()\nasync def a(request):\n    request.app.state.svc.go()\n",
        "@functools.lru_cache\n@contextmanager\ndef svc():\n    yield Svc()\n"
        + A
        + "with svc() as s:\n        s.go()\n",
        f"{SCOPE}Svc()\n{A}async with scope() as s:\n        s.go()\n",
        (
            "class Cm:\n    def __enter__(self):\n        return Svc()\n    def __exit__(self, *p):\n        pass\n"
            "@functools.lru_cache\ndef cm():\n    return Cm()\n" + A + "with cm() as s:\n        s.go()\n"
        ),
    ],
)
def test_service_that_a_factory_gives(tmp_path: Path, source: str) -> None:
    """A method of an object of the project is followed wherever the object was made, as the one of a client is."""
    assert chains(entries_of(tmp_path, SERVICE + source)) == ["a -> Svc.go"]


@pytest.mark.parametrize(
    ("use", "expected"),
    [
        ("svc().size", ["a -> Svc.size"]),
        ("x.append(svc().go)", []),
        ("await svc().later()", []),
    ],
)
def test_attribute_of_a_service(tmp_path: Path, use: str, expected: list[str]) -> None:
    """A property of such an object runs when it is read, and a method only when it is called."""
    more = "    @property\n    def size(self):\n        time.sleep(1)\n    async def later(self):\n        pass\n"
    assert chains(entries_of(tmp_path, f"{SERVICE}{more}{CACHED}{A}{use}\n")) == expected


def test_client_of_a_service(tmp_path: Path) -> None:
    """The client in an attribute of such an object is one too, and so is what the object enters."""
    source = (
        "class Svc:\n    def __init__(self):\n        self.r = redis.Redis()\n"
        "    def __enter__(self):\n        time.sleep(1)\n"
        "@functools.lru_cache\ndef svc():\n    return Svc()\n" + A + "svc().r.get(1)\n    with svc():\n        pass\n"
    )
    assert targets(entries_of(tmp_path, source)) == ["time.sleep", "redis.Redis.get"]


def test_client_of_an_async_context_manager(tmp_path: Path) -> None:
    """What ``async with`` gives is known for a function of the project; one that only returns an object is another."""
    use = A + "async with scope() as r:\n        r.get(1)\n"
    assert targets(entries_of(tmp_path, f"{SCOPE}redis.Redis()\n{use}")) == ["redis.Redis.get"]
    plain = f"def scope():\n    return vendor.connect()\n{use}"
    assert targets(entries_of(tmp_path, plain, "vendor")) == ["vendor.connect"]


TASK = "import celery\n@celery.shared_task\ndef task():\n    asyncio.run(work())\nasync def work():\n    slow()\n"


@pytest.mark.parametrize(
    ("source", "expected"),
    [
        ("", []),
        ("async def a():\n    await work()\n", ["work -> slow"]),
        # An ``await`` takes the place of ``asyncio.run`` where the function becomes a coroutine.
        (
            "@router.get('/')\ndef route(session: Session):\n    session.commit()\n    asyncio.run(work())\n",
            ["work -> slow"],
        ),
        # In the thread of a request, and in a script, the event loop is one of its own too.
        ("@router.get('/')\ndef route():\n    asyncio.run(work())\n", []),
        ("asyncio.run(work())\n", []),
        ("x = Depends(work)\n", ["work -> slow"]),
        ("TABLE = {'x': work}\n", ["work -> slow"]),
        # Kwik calls a method in the place of one of its own.
        (
            (
                "from kwik.crud import AutoCRUD\nclass Books(AutoCRUD):\n    def create(self, **p):\n        slow()\n"
                "@celery.shared_task\ndef t():\n    Books().create()\n"
            ),
            ["Books.create -> slow"],
        ),
        (
            "@router.get('/')\nasync def get():\n    slow()\n@celery.shared_task\ndef t():\n    asyncio.run(get())\n",
            ["get -> slow"],
        ),
        ("async def a():\n    slow()\n", ["a -> slow"]),
        ("async def a():\n    task()\n", ["a -> task -> work -> slow"]),
        (
            (
                "async def a(s=Depends(f)):\n    s.x()\ndef f():\n    return S()\n"
                "class S:\n    def x(self):\n        work()\n"
            ),
            ["work -> slow"],
        ),
    ],
)
def test_code_that_only_tasks_lead_to(tmp_path: Path, source: str, expected: list[str]) -> None:
    """A task has the event loop of its worker for itself; what other code runs as well counts, without the task."""
    entries = entries_of(tmp_path, SLOW + TASK + source)
    assert chains(entries) == expected
    assert not [entry for entry in entries if "also from" in entry.message]


def test_every_way_in_is_named(tmp_path: Path) -> None:
    """The one entry of a call names the other functions that need an edit, up to a number."""
    callers = "".join(f"async def {name}():\n    slow()\n" for name in "bcdef")
    callers += "async def outer():\n    await b()\n"
    source = f"{SLOW}{callers}class H(Hook):\n    def run(self):\n        slow()\n"
    [entry] = entries_of(tmp_path, source)
    assert entry.message == (
        "`time.sleep` blocks the event loop: `app.m.b` -> `app.m.slow`; "
        "also from `app.m.H.run`, `app.m.c`, `app.m.d` and 2 more"
    )


# -- what to do ------------------------------------------------------------------------------------------------


MOVE = "move the code that needs it to a function of its own, and `await run_blocking(...)` that"
SQLITE = (
    "a connection of `sqlite3` works only in the thread that made it: move all that uses it to one function, or one "
    "for each side of an `await`, with a connection of its own that it commits (two transactions), and "
    "`await run_blocking(...)` that"
)
ONE_THREAD = (
    "to one function without the session, so that one thread does all of it, and `await run_blocking(...)` that"
)
STRETCH = f"move each stretch between two awaits, with all its calls that block, {ONE_THREAD}"
LOOP = f"move the whole loop {ONE_THREAD}"
SPLIT = (
    "the loop also awaits: where a round needs the one before, `await run_blocking(...)` each call; "
    f"otherwise load the data first, and move what blocks {ONE_THREAD}"
)
NEXT = "the generator has to end in the thread, and no `StopIteration` can leave it, so `next` needs a default"
PARSE = "def parse(lines):\n    head = next(lines)\n    return [head, *lines]\n"
RUN_SYNC = "`run_sync` runs its function in the event loop: `await run_blocking(...)` before or after it"
CALLBACK = "a callback of the event loop cannot await: let it start a task of a coroutine that does `await run_blocking"
SIGNAL = "register it with `loop.add_signal_handler(...)`, and let it start a task of a coroutine that does `await run_"
GENERATOR = "a generator expression cannot await: give the thread a function that reads all of it"
TIMES = "class C:\n    def __init__(self):\n        time.sleep(1)\n    def go(self):\n        time.sleep(1)\n"


@pytest.mark.parametrize(
    ("source", "fix"),
    [
        (A + "time.sleep(1)\n", "`await run_blocking(time.sleep, ...)`, with"),
        (A + "redis.Redis().ping()\n", "`await run_blocking(redis.Redis().ping)`, with"),
        # A thread has to do more than the call: what is read from it later, or what makes its object.
        (A + "with open(x) as f:\n        f.read()\n", MOVE),
        (A + "return open(x).read()\n", MOVE),
        (A + "return Path(x).open()\n", MOVE),
        (A + "with requests.get(x) as r:\n        pass\n", MOVE),
        (A + "return sqlite3.connect(x)\n", SQLITE),
        (A + "return requests.get(x, stream=True)\n", MOVE),
        (A + "return requests.get(x, stream=False)\n", "`await run_blocking(requests.get, ...)`, with"),
        (A + "smtplib.SMTP(x).send_message(x)\n", MOVE),
        (f"{'r' * 61} = redis.Redis()\n{A}{'r' * 61}.get(x)\n", MOVE),
        (A + "redis.Redis(\n    ).get(x)\n", MOVE),
        ("c = sqlite3.connect(':memory:')\n" + A + "c.execute(x)\n", SQLITE),
        ("c = sqlite3.connect(':memory:')\ndef go():\n    c.execute(1)\n" + A + "go()\n", SQLITE),
        ("def go():\n    sqlite3.connect('f').execute(1)\n" + A + "go()\n", "`await run_blocking(go)` in `app.m.a`"),
        # One thread for a loop.
        (A + "return [requests.get(u) for u in x]\n", f"{LOOP}, with"),
        (A + "for u in x:\n        requests.get(u)\n", f"{LOOP}, with"),
        (A + "while x:\n        time.sleep(1)\n", f"{LOOP}, with"),
        (A + "for u in requests.get(x):\n        pass\n", "`await run_blocking(requests.get, ...)`, with"),
        (A + "return [u for u in requests.get(x)]\n", "`await run_blocking(requests.get, ...)`, with"),
        (SLOW + A + "for u in x:\n        slow(u)\n", f"{LOOP} in `app.m.a`, with"),
        # A loop that waits as well cannot go as it is; one inside it can.
        (A + "for u in x:\n        requests.post(await u)\n", f"{SPLIT}, with"),
        (SLOW + A + "for u in x:\n        slow(u)\n        await u\n", f"{SPLIT} in `app.m.a`, with"),
        (A + "while await x:\n        time.sleep(1)\n", f"{SPLIT}, with"),
        (A + "async for u in x:\n        requests.post(u)\n", f"{SPLIT}, with"),
        (A + "return [requests.get(await u) for u in x]\n", f"{SPLIT}, with"),
        (A + "return [requests.get(u) async for u in x]\n", f"{SPLIT}, with"),
        (A + "for u in x:\n        await u\n        for v in u:\n            requests.get(v)\n", f"{LOOP}, with"),
        (A + "for u in await x:\n        requests.get(u)\n    await x\n", f"{LOOP}, with"),
        # What reads a generator expression, or calls a function at once, is what the thread runs.
        (A + "any(requests.get(u) for u in x)\n", "`await run_blocking(any, ...)`, with"),
        (SLOW + A + "any(slow(u) for u in x)\n", "`await run_blocking(any, ...)` in `app.m.a`"),
        (A + "','.join(open(u) for u in x)\n", "`await run_blocking(','.join, ...)`"),
        # A list is no iterator, and the generator has to end in the thread, without a ``StopIteration``.
        (A + "next(requests.get(u) for u in x)\n", f"`await run_blocking(lambda: next(..., None))`: {NEXT}, with"),
        (A + "next((requests.get(u) for u in x), 1)\n", "`await run_blocking(lambda: next(...))`: the values are"),
        (ROWS + A + "next(rows())\n", f"`await run_blocking(lambda: next(rows(...), None))` in `app.m.a`: {NEXT}"),
        (ROWS + A + "await run_blocking(print, next(rows(), 1))\n", "`await run_blocking(lambda: next(...))` in `app"),
        (SLOW + A + "next(map(slow, x))\n", f"`await run_blocking(lambda: next(map(...), None))` in `app.m.a`: {NEXT}"),
        (
            A + "next(redis.Redis().sscan_iter(x))\n",
            f"`await run_blocking(lambda: next(redis.Redis().sscan_iter(...), None))`: {NEXT}",
        ),
        (SLOW + A + "next(slow(x))\n", "`await run_blocking(slow, ...)` in `app.m.a`"),
        (ROWS + A + "g = rows()\n    next(g)\n    list(g)\n", "`await run_blocking(lambda: iter(list(rows(...))))` in"),
        (SLOW + A + "g = map(slow, x)\n    next(g)\n", "`await run_blocking(lambda: iter(list(map(...))))` in"),
        # So may code that is not known to loop over what it gets.
        (ROWS + PARSE + A + "parse(rows())\n", "`await run_blocking(lambda: iter(list(rows(...))))` in"),
        (SLOW + PARSE + A + "parse(map(slow, x))\n", "`await run_blocking(lambda: iter(list(map(...))))` in"),
        (ROWS + REPORT + A + "Report(rows())\n", "`await run_blocking(lambda: iter(list(rows(...))))` in"),
        (ROWS + A + "next(rows() if x else x)\n", "`await run_blocking(lambda: iter(list(rows(...))))` in"),
        (ROWS + A + "made(rows())\n", "`await run_blocking(lambda: iter(list(rows(...))))` in"),
        (ROWS + A + "frozenset(rows())\n", "`await run_blocking(list, rows(...))` in `app.m.a`"),
        (ROWS + A + "for row in rows():\n        pass\n", "`await run_blocking(list, rows(...))` in `app.m.a`"),
        (A + "return (requests.get(u) for u in x)\n", GENERATOR),
        (SLOW + A + "sorted(x, key=slow)\n", "`await run_blocking(sorted, ...)` in `app.m.a`"),
        (SLOW + A + "x.sort(key=slow)\n", "`await run_blocking(x.sort, ...)` in `app.m.a`"),
        (SLOW + A + "f = slow\n    sorted(x, key=slow)\n", "`await run_blocking(sorted, ...)` in `app.m.a`"),
        (A + "sorted(x, key=lambda u: requests.get(u))\n", "`await run_blocking(sorted, ...)`, with"),
        (A + "sorted(x, key=requests.get)\n", "`await run_blocking(sorted, ...)`, with"),
        (A + "sorted(x, key=lambda y: max(y, key=lambda z: open(z)))\n", "`await run_blocking(sorted, ...)`, with"),
        (A + "sorted(x, key=lambda y: map(requests.get, y))\n", "`await run_blocking(sorted, ...)`, with"),
        (A + "f = lambda: time.sleep(1)\n    f()\n", "`await run_blocking(f)`, with"),
        # Where the result is lazy, a thread that only makes it changes nothing.
        (
            SLOW + A + "map(slow, x)\n",
            "`await run_blocking(lambda: list(map(...)))` in `app.m.a`: the values are made one",
        ),
        (
            A + "filter(lambda u: requests.get(u), x)\n",
            "`await run_blocking(lambda: list(filter(...)))`: the values are",
        ),
        (A + "itertools.starmap(requests.get, x)\n", "`await run_blocking(lambda: list(itertools.starmap(...)))`"),
        (A + "redis.Redis().sscan_iter(x)\n", "`await run_blocking(lambda: list(redis.Redis().sscan_iter(...)))`"),
        (A + "redis.Redis().pubsub().listen()\n", MOVE),
        ("import collections\n" + SLOW + A + "collections.defaultdict(slow)\n", MOVE),
        # The event loop calls it, or a signal does.
        (SLOW + A + "asyncio.get_running_loop().call_soon(slow)\n", CALLBACK),
        (A + "x.add_done_callback(lambda t: time.sleep(1))\n", CALLBACK),
        (SLOW + A + "signal.signal(1, slow)\n", SIGNAL),
        # Without a call in the source, or of what is no plain function.
        (TIMES + A + "C()\n", "`await run_blocking(C)` in `app.m.a`, with"),
        (TIMES + "async def a(c: C):\n    c.go()\n", "`await run_blocking(c.go)` in `app.m.a`, with"),
        (PROPERTY + "async def a(c: C):\n    c.p = 1\n", f"{MOVE} in `app.m.a`"),
        ("@contextmanager\ndef cm():\n    yield open('f')\n" + A + "with cm():\n        pass\n", MOVE),
        ("class C:\n    def __enter__(self):\n        open('f')\n" + A + "with C():\n        pass\n", MOVE),
        (
            f"import dataclasses as d\n@d.dataclass\nclass C:\n    def __post_init__(self):\n        open(1)\n{A}C()\n",
            "`await run_blocking(C)` in `app.m.a`",
        ),
        (
            ONE + "@deco\nasync def a():\n    pass\n",
            "give the decorator an `async def` wrapper for coroutine functions",
        ),
        (RUNS_SYNC.format("slow") + SLOW, f"{RUN_SYNC} in `app.m.a`"),
        (RUNS_SYNC.format("lambda s: open('f')"), f"{RUN_SYNC}, with"),
        # The ``await`` goes to the last ``async def`` on the way.
        ("from app.kept import later\n" + A + "await later()\n", "`await run_blocking(time.sleep, ...)`, with"),
    ],
)
def test_fix(tmp_path: Path, source: str, fix: str) -> None:
    """The fix is where an ``await`` can stand, and gives the thread all that has to run in it."""
    [entry] = entries_of(tmp_path, source)
    assert (entry.fix or "").startswith(fix)
    assert (entry.fix or "").endswith("with `kwik.concurrency.run_blocking`")


@pytest.mark.parametrize(
    ("source", "fix"),
    [
        # Of several places in the same function, one where the call can be replaced goes first.
        (SLOW + RUNS_SYNC.format("slow") + "    slow()\n", "`await run_blocking(slow)` in `app.m.a`"),
        (
            SLOW + A + "await run_blocking(lambda: slow())\n    any(slow() for u in x)\n",
            "`await run_blocking(any, ...)`",
        ),
        (
            SLOW + "def z():\n    f = slow\n    min(1, key=slow)\n" + A + "sorted(x, key=slow)\n",
            "`await run_blocking(sorted",
        ),
    ],
)
def test_fix_among_several_places(tmp_path: Path, source: str, fix: str) -> None:
    """The fix is for a place that the chain goes through."""
    [entry] = entries_of(tmp_path, source)
    assert (entry.fix or "").startswith(fix)


def test_fix_of_one_call_beside_others(tmp_path: Path) -> None:
    """What a coroutine blocks that a function awaits, or a callback that it leaves, is no step of its own call."""
    calls = "x.call_soon(slow)\n    x.call_soon(lambda: open('f'))\n    time.sleep(1)\n"
    entries = entries_of(tmp_path, f"{SLOW}{A}await b()\n    {calls}async def b():\n    time.sleep(2)\n")
    assert [(entry.fix or "").startswith(CALLBACK) for entry in entries] == [True, True, False, False]
    assert {(entry.fix or "").partition(",")[0] for entry in entries[2:]} == {"`await run_blocking(time.sleep"}


def test_fix_of_several_calls(tmp_path: Path) -> None:
    """A function with several calls that block, one after the other, needs one thread for all of them."""
    source = f"{SLOW}{A}slow()\n    time.sleep(1)\nasync def b():\n    slow()\n"
    first, second = entries_of(tmp_path, source)
    assert (first.fix or "").startswith(f"{STRETCH} in `app.m.a`, with")
    assert (second.fix or "").startswith(f"{STRETCH}, with")


@pytest.mark.parametrize(
    ("between", "is_one_stretch"),
    [
        ("await x", False),
        ("row = load()", False),
        ("row = s.scalar(1)", False),
        ("s.add(x)", False),
        ("made(s)", False),
        ("yield x", False),
        ("async with x:\n        requests.post(x)", False),
        ("async for y in x:\n        pass", False),
        ("with rolled_back_session(made()):\n        pass", False),
        ("with s.begin():\n        requests.post(x)", False),
        ("with rolled_back_session(made()):\n        requests.post(x)", False),
        ("with made(x):\n        requests.post(x)", True),
        ("made(x)", True),
        ("async def b():\n        await x", True),
    ],
)
def test_calls_with_an_await_between_them(tmp_path: Path, between: str, *, is_one_stretch: bool) -> None:
    """Calls on both sides of an ``await``, one that the conversion adds or a use of the session have no one thread."""
    source = f"{LOAD}async def a(s: Session, x):\n    requests.post(x)\n    {between}\n    requests.post(x)\n"
    fix = STRETCH if is_one_stretch else "`await run_blocking(requests.post, ...)`"
    assert {(entry.fix or "").partition(", with `")[0] for entry in entries_of(tmp_path, source)} == {fix}


def test_calls_of_two_definitions(tmp_path: Path) -> None:
    """Only one of several definitions of a function runs, so that their calls have no stretch in common."""
    call = "        requests.post(x)\n"
    source = f"if made():\n    async def a(x):\n{call}else:\n    async def a(x):\n{call}{call}"
    fixes = [(entry.fix or "").partition(", with `")[0] for entry in entries_of(tmp_path, source)]
    assert fixes == ["`await run_blocking(requests.post, ...)`", STRETCH, STRETCH]


@pytest.mark.parametrize(
    "use",
    [
        "c.execute(x)",
        "await x\n    c.execute(x)",
        "for u in x:\n        c.execute(u)",
        "for u in x:\n        c.execute(u)\n        await u",
        "sqlite3.connect(x).execute(x)",
    ],
)
def test_connection_that_the_function_makes(tmp_path: Path, use: str) -> None:
    """No thread but the one that made a connection of ``sqlite3`` may use it, whatever is between the calls."""
    source = f"{A}c = sqlite3.connect(x)\n    rows = c.execute(x).fetchall()\n    {use}\n"
    fixes = {(entry.fix or "").partition(", with `")[0] for entry in entries_of(tmp_path, source)}
    assert fixes == {SQLITE}


@pytest.mark.parametrize(
    ("end", "is_given"),
    [
        ("return c", True),
        ("return c.cursor()", True),
        ("return c.executemany(1, [])", True),
        ("return c.cursor().execute(1)", True),
        ("return c.cursor().executemany(1, [])", True),
        ("yield c", True),
        ("return c.execute(1).fetchall()", False),
        ("return c.execute(1).lastrowid", False),
        ("return c.total_changes", False),
        ("yield from c.execute(1)", False),
        ("for row in c.execute(1):\n        yield row", False),
    ],
)
def test_connection_that_a_helper_gives(tmp_path: Path, end: str, *, is_given: bool) -> None:
    """A thread cannot run a function that makes a connection of ``sqlite3`` for the event loop to use."""
    helper = f"def helper():\n    c = sqlite3.connect('f')\n    c.execute('pragma')\n    {end}\n"
    fixes = {(entry.fix or "").partition(" in `")[0] for entry in entries_of(tmp_path, f"{helper}{A}helper()\n")}
    alone = "`await run_blocking(list, helper(...))`" if "yield" in end else "`await run_blocking(helper)`"
    assert fixes == {SQLITE if is_given else alone}


@pytest.mark.parametrize("given", ["c", "c.cursor()"])
def test_connection_that_a_context_manager_gives(tmp_path: Path, given: str) -> None:
    """What such a function yields is for the ``with``, unlike the rows that a generator takes from a cursor."""
    helper = f"def helper():\n    c = sqlite3.connect('f')\n    c.execute('pragma')\n    yield {given}\n"
    entries = entries_of(tmp_path, f"@contextmanager\n{helper}{A}with helper():\n        pass\n")
    assert {(entry.fix or "").partition(" in `")[0] for entry in entries} == {SQLITE}


def test_calls_around_a_loop_that_awaits(tmp_path: Path) -> None:
    """What is before or after such a loop, or inside it, has no stretch in common with the other."""
    loop = "for y in x:\n        requests.post(y)\n        await y\n        requests.post(y)\n"
    entries = entries_of(tmp_path, f"{A}requests.post(x)\n    {loop}    requests.post(x)\n")
    alone = "`await run_blocking(requests.post, ...)`"
    assert [(entry.fix or "").partition(", with `")[0] for entry in entries] == [alone, SPLIT, SPLIT, alone]


SESSION = "the session or context has to stay in the event loop: "


@pytest.mark.parametrize(
    "source",
    [
        "def go(s: Session):\n    s.add(1)\n    time.sleep(1)\nasync def a(s: Session):\n    go(s)\n",
        "def go(c: Context):\n    time.sleep(1)\nasync def a(c):\n    go(c)\n",
        "def go(ctx):\n    time.sleep(1)\nasync def a(c):\n    go(c)\n",
        "db = Session(eng)\ndef go():\n    db.add(1)\n    time.sleep(1)\nasync def a():\n    go()\n",
        "def go(k):\n    time.sleep(1)\n    use(k)\ndef use(s: Session):\n    s.add(1)\nasync def a(c):\n    go(c)\n",
        (
            "class C:\n    def __init__(self, s: Session):\n        self.s = s\n"
            "    def go(self):\n        made(self.s)\n        time.sleep(1)\nasync def a(c: C):\n    c.go()\n"
        ),
        (
            "class C:\n    def __init__(self, s: Session):\n        self.s = s\n"
            "    def go(self):\n        self.s.add(1)\n"
            "        time.sleep(1)\nasync def a(c: C):\n    c.go()\n"
        ),
    ],
)
def test_session_stays_in_the_event_loop(tmp_path: Path, source: str) -> None:
    """A function that has a session, or calls one that does, is not given to a thread as a whole."""
    [entry] = entries_of(tmp_path, source)
    started = "app.m.C.go" if "class C" in source else "app.m.go"
    assert (entry.fix or "").startswith(f"{SESSION}move what blocks out of `{started}` to a function without it, ")
    assert "`await run_blocking(...)` that in `app.m.a`" in (entry.fix or "")


def test_session_beside_a_thread(tmp_path: Path) -> None:
    """A session given to the call itself stays too; one that a function makes for itself goes with it."""
    source = "def go():\n    s = Session(eng)\n    s.add(1)\n    time.sleep(1)\nasync def a():\n    go()\n"
    source += "async def b(s: Session):\n    requests.post(1, s)\n    requests.get(1)\n"
    source += (
        "def run():\n    time.sleep(1)\n    x.run_until_complete(use(None))\nasync def use(s: Session):\n    pass\n"
    )
    source += "async def c():\n    run()\n"
    own, given, after, loop = entries_of(tmp_path, source)
    assert (after.fix or "").startswith("`await run_blocking(requests.get, ...)`")
    assert (own.fix or "").startswith("`await run_blocking(go)`")
    assert (loop.fix or "").startswith("`await run_blocking(run)`")
    assert (given.fix or "").startswith(f"{SESSION}move what blocks to a function without it")


CALL_SYNC = "call the library through `await kwik.bridge.call_sync(session, library_call, ...)`, and use "


@pytest.mark.parametrize(
    ("source", "fix"),
    [
        (
            SLOW + "class H(Hook):\n    def run(self):\n        slow()\n",
            f"{CALL_SYNC}`kwik.bridge.wait(run_blocking(slow))` in",
        ),
        (
            "class H(Hook):\n    def run(self):\n        with open('f'):\n            pass\n",
            (
                f"{CALL_SYNC}`kwik.bridge.wait(run_blocking(fn, ...))` in `app.m.H.run`, "
                "where `fn` has all that blocks and no session, with `kwik.concurrency.run_blocking`"
            ),
        ),
        (
            "class H(sqlalchemy.TypeDecorator):\n    def process_bind_param(self, value, d):\n        open('f')\n",
            (
                "nothing can wait in `app.m.H.process_bind_param`: do the work before or after it, in async code "
                "that does `await run_blocking(...)`, with `kwik.concurrency.run_blocking`"
            ),
        ),
        (
            "import logging\nclass H(logging.Handler):\n    def emit(self, r):\n        open('f')\n",
            "nothing can wait in",
        ),
        (
            "import json\nclass H(json.JSONEncoder):\n    def default(self, o):\n        open('f')\n",
            "nothing can wait in",
        ),
    ],
)
def test_fix_in_a_method_that_a_library_calls(tmp_path: Path, source: str, fix: str) -> None:
    """The bridge waits only when the call into the library goes through it, which some libraries do not allow."""
    [entry] = entries_of(tmp_path, source)
    assert (entry.fix or "").startswith(fix)


# -- handlers of events ----------------------------------------------------------------------------------------


@pytest.mark.parametrize(
    ("source", "line", "calls"),
    [
        ("def on(s):\n    time.sleep(1)\nevent.listen(Session, 'x', on)\n", "def on(s):", ["time.sleep"]),
        (SLOW + "def on(s):\n    slow()\nevent.listen(Session, 'x', on)\n", "def on(s):", ["time.sleep"]),
        (
            "@event.listens_for(Session, 'x')\ndef on(m, connection: sqlalchemy.Connection, t):\n    time.sleep(1)\n",
            "def on(m, connection: sqlalchemy.Connection, t):",
            ["time.sleep"],
        ),
        (
            "@event.listens_for(Session, 'x')\ndef on(s):\n    requests.get(1)\n    open('f')\n",
            "def on(s):",
            ["requests.get", "open"],
        ),
        (
            "event.listen(Session, 'x', lambda s: time.sleep(1))\n",
            "event.listen(Session, 'x', lambda s: time.sleep(1))",
            ["time.sleep"],
        ),
        (
            SLOW + "async def a(s):\n    event.listen(s, 'x', lambda s: slow())\n",
            "event.listen(s, 'x', lambda s: slow())",
            ["time.sleep"],
        ),
        # The lambda is another handler, that the first one only registers.
        (
            "@event.listens_for(Session, 'x')\ndef on(s):\n    event.listen(s, 'y', lambda s: open('f'))\n",
            "event.listen(s, 'y', lambda s: open('f'))",
            ["open"],
        ),
    ],
)
def test_handler_has_one_entry_for_all_it_does(tmp_path: Path, source: str, line: str, calls: list[str]) -> None:
    """A handler that blocks, itself or through what it calls, has one entry with every call."""
    [entry] = entries_of(tmp_path, source)
    assert (entry.code, line_of(entry)) == ("CV071", line)
    told = entry.message.partition("and calls ")[2]
    assert [part.split("`")[1] for part in told.split("), ")] == calls
    assert ("through `app.m.slow`" in told) == ("slow()" in source)
    assert "also from" not in told


@pytest.mark.parametrize(
    "source",
    [
        "@event.listens_for(Session, 'x')\ndef on(s):\n    s.info.clear()\n",
        ON + "after_commit(s, open, 1)\n    after_commit(s, lambda: open(1))\n",
        SLOW + "event.listen(Session, 'x', lambda s: asyncio.to_thread(slow))\n",
        SLOW + "event.listen(Session, 'x', lambda s: after_commit(s, lambda: slow()))\n",
        "event.listen(Session, 'x', made)\n",
        "@made.listens_for(Session, 'x')\ndef on(s):\n    time.sleep(1)\n",
        "def on(s):\n    time.sleep(1)\nmade.listen(Session, 'x', on)\n",
    ],
)
def test_handler_that_does_not_block(tmp_path: Path, source: str) -> None:
    """A handler without blocking calls, one that leaves them to a thread, and one of another library have no entry."""
    assert entries_of(tmp_path, source) == []


def test_function_of_a_library_as_a_handler(tmp_path: Path) -> None:
    """A function that blocks and is given to ``listen`` by name has the entry of a handler."""
    [entry] = entries_of(tmp_path, "event.listen(Session, 'x', partial(requests.get, 'u'))\n")
    label = "`requests.get`, given to `listen` in `app.m`,"
    message = f"{label} is a handler of SQLAlchemy events, which runs in the event loop"
    assert (entry.code, entry.message) == ("CV071", message)


def test_handler_beside_other_code(tmp_path: Path) -> None:
    """What the function around a lambda does, or a coroutine that a handler only starts, is not of the handler."""
    source = (
        "async def a(s):\n    time.sleep(1)\n    event.listen(s, 'x', lambda s: open('f'))\n"
        f"{ON}asyncio.ensure_future(go())\nasync def go():\n    open('g')\n"
    )
    entries = entries_of(tmp_path, source)
    assert [(entry.code, line_of(entry)) for entry in entries] == [
        ("CV070", "time.sleep(1)"),
        ("CV071", "event.listen(s, 'x', lambda s: open('f'))"),
        ("CV070", "open('g')"),
    ]
    assert "time.sleep" not in entries[1].message


def test_handler_that_calls_a_function_of_the_setting(tmp_path: Path) -> None:
    """A function of the project that blocks as a whole is one call of the handler."""
    native = "import time\ndef crunch():\n    time.sleep(1)\n"
    source = "from app.native import crunch\n@event.listens_for(Session, 'x')\ndef on(s):\n    crunch()\n"
    [entry] = entries_of(tmp_path, source, "app.native", native=native)
    assert entry.message.endswith(f"calls `app.native.crunch` (line {entry.line + 1})")


def test_call_of_a_handler_and_of_async_code(tmp_path: Path) -> None:
    """A call that a handler and async code share is in the entry of the handler, which names the other."""
    source = (
        SLOW + "@event.listens_for(Session, 'x')\ndef on(s):\n    slow()\nasync def a():\n    slow()\n    open('f')\n"
    )
    handler, other = entries_of(tmp_path, source)
    assert (handler.code, other.code, line_of(other)) == ("CV071", "CV070", "open('f')")
    assert handler.message.endswith("through `app.m.slow`); also from `app.m.a`")


# -- the whole project -----------------------------------------------------------------------------------------------


def test_calls_of_a_handler_that_async_code_makes_too(tmp_path: Path) -> None:
    """None of the calls of a handler has an entry of its own, and they are told in the order of the source."""
    source = f"def both():\n    open('f')\n    time.sleep(1)\n{A}both()\n{ON}both()\n    requests.get(1)\n"
    [entry] = entries_of(tmp_path, source)
    assert entry.code == "CV071"
    told = re.findall(r"`([a-z.]+)` \(line (\d+)", entry.message)
    assert [name for name, _ in told] == ["open", "time.sleep", "requests.get"]
    assert [int(line) for _, line in told] == sorted(int(line) for _, line in told)


def test_nothing_in_the_tests(tmp_path: Path) -> None:
    """What blocks in a test, or because of one, has no entry, whichever way the tests run it."""
    files = {
        "src/app/m.py": (
            "import time\nclass Client:\n    def send(self):\n        time.sleep(1)\n"
            "def export():\n    time.sleep(2)\nasync def zoo(c: Client):\n    c.send()\n"
        ),
        "tests/test_m.py": (
            "import time\nfrom sqlalchemy import event\nfrom vendor import Hook\nfrom app.m import Client, export\n"
            "class Fake(Client):\n    def send(self):\n        time.sleep(3)\ndef wait():\n    time.sleep(4)\n"
            "async def test_a(session):\n    wait()\n    export()\n    Client().send()\n"
            "    event.listen(session, 'x', lambda s: export())\nclass H(Hook):\n    def run(self):\n        export()\n"
            "@event.listens_for(Client, 'x')\ndef on(s):\n    export()\n"
            "async def test_b(session):\n    event.listen(session, 'x', time.sleep)\n"
        ),
    }
    analysis = analyse_(tmp_path, project(tmp_path, files))
    [entry] = report(analysis, analysis.facts.config)
    assert line_of(entry) == "time.sleep(1)"
    assert entry.message == "`time.sleep` blocks the event loop: `app.m.zoo` -> `app.m.Client.send`"


def test_task_that_a_test_or_a_script_runs(tmp_path: Path) -> None:
    """Neither makes the code of a task count: only what runs beside other code does."""
    tasks = "import asyncio, time, celery\n@celery.shared_task\ndef task():\n    asyncio.run(work())\n"
    files = {
        "src/app/m.py": tasks + "async def work():\n    time.sleep(1)\n",
        "tests/test_m.py": "from app.m import work\nasync def test_a():\n    await work()\n",
    }
    analysis = analyse_(tmp_path, project(tmp_path, files))
    assert report(analysis, analysis.facts.config) == []
    write(tmp_path / "pyproject.toml", '[project.scripts]\nwork = "app.m:work"\n')
    analysis = analyse_(tmp_path)
    assert report(analysis, analysis.facts.config) == []
    write(tmp_path / "pyproject.toml", '[tool.kwik-migrate]\nasync_roots = ["app.m:work"]\n')
    analysis = analyse_(tmp_path)
    assert chains(report(analysis, analysis.facts.config)) == ["work"]


def test_kwik_itself(tmp_path: Path) -> None:
    """A function that the API table marks is followed into where the project defines it."""
    files = {
        "src/kwik/security.py": "import bcrypt\ndef get_password_hash(p):\n    return bcrypt.hashpw(p, b'')\n",
        "src/kwik/m.py": "from kwik.security import get_password_hash\nasync def a(p):\n    get_password_hash(p)\n",
    }
    analysis = analyse_(tmp_path, project(tmp_path, files))
    [entry] = report(analysis, analysis.facts.config)
    assert entry.message == "`bcrypt.hashpw` blocks the event loop: `kwik.m.a` -> `kwik.security.get_password_hash`"


def test_api_table_without_the_setting(tmp_path: Path) -> None:
    """What the API table marks blocks whatever the setting says."""
    source = (
        "from kwik.security import get_password_hash\nasync def a(p):\n    time.sleep(1)\n    get_password_hash(p)\n"
    )
    analysis = source_analysis(tmp_path, IMPORTS + source)
    entries = report(analysis, replace(analysis.facts.config, blocking_modules=()))
    assert targets(entries) == ["kwik.security.get_password_hash"]


PROJECT = {
    "src/app/clients.py": (
        "import redis\nimport requests\nfrom kwik.security import get_password_hash\n\ncache = redis.Redis()\n\n\n"
        "class Mailer:\n    def __init__(self):\n        self.http = requests.Session()\n\n"
        "    def send(self, text):\n        return self.http.post('/mail', text).json()\n\n\n"
        "def cached(key):\n    return cache.get(key).decode()\n\n\n"
        "def hashed(text):\n    return get_password_hash(text)\n"
    ),
    "src/app/hooks.py": (
        "import time\nfrom sqlalchemy import event\nfrom sqlalchemy.orm import Session\nfrom vendor import Hook\n"
        "from app.clients import Mailer, cached\n\n\nclass Limit(Hook):\n    def check(self, key):\n"
        "        time.sleep(1)\n        return cached(key)\n\n\n@event.listens_for(Session, 'after_commit')\n"
        "def notify(session):\n    Mailer().send('done')\n"
    ),
    "src/app/routes.py": (
        "import time\nfrom fastapi import APIRouter, Depends\nfrom kwik.concurrency import run_blocking\n"
        "from kwik.crud import crud_users\nfrom kwik.dependencies import Session\n"
        "from app.clients import Mailer, cached, hashed\n\nrouter = APIRouter()\n\n\n"
        "def limit(key: str):\n    time.sleep(1)\n\n\n"
        "@router.get('/users', dependencies=[Depends(limit)])\ndef users(session: Session, context):\n"
        "    with open('log') as log:\n        log.write('users')\n"
        "    return crud_users.get(entity_id=cached('user'), context=context)\n\n\n"
        "@router.get('/plain')\ndef plain():\n    return cached('plain')\n\n\n"
        "@router.post('/mail')\nasync def mail(mailer: Mailer):\n    await run_blocking(hashed, 'x')\n"
        "    await run_blocking(lambda: hashed('y'))\n    mailer.send('hello')\n"
    ),
}


def test_all_entries_of_a_project(tmp_path: Path) -> None:
    """Several shapes together give these entries and no other, in the order of the source, whatever the index has."""
    analysis = analyse_(tmp_path, project(tmp_path, PROJECT))
    entries = report(analysis, analysis.facts.config)
    assert [(e.code, e.path.name, line_of(e), e.message.partition(": ")[2] or e.message) for e in entries] == [
        (
            "CV070",
            "clients.py",
            "return cache.get(key).decode()",
            "`app.routes.users` -> `app.clients.cached`; also from `app.hooks.Limit.check`",
        ),
        ("CV070", "hooks.py", "time.sleep(1)", "`app.hooks.Limit.check`; a library calls `app.hooks.Limit.check`"),
        (
            "CV071",
            "hooks.py",
            "def notify(session):",
            (
                "`app.hooks.notify` is a handler of SQLAlchemy events, which runs in the event loop, and calls "
                "`requests.Session.post` (line 13 of `app.clients`, through `app.clients.Mailer.send`); "
                "also from `app.routes.mail`"
            ),
        ),
        ("CV070", "routes.py", "with open('log') as log:", "`app.routes.users`"),
    ]
    assert report(analyse_backwards(tmp_path), analysis.facts.config) == entries
