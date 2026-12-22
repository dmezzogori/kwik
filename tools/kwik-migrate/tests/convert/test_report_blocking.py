"""Tests for the report of blocking calls that run in the event loop, and of handlers of events that make some."""

from dataclasses import replace
from pathlib import Path

import pytest
from kwik_migrate.convert.report_blocking import report
from kwik_migrate.report import Entry

from .conftest import analyse_, analyse_backwards, project
from .snippets import KWIK, source_analysis

IMPORTS = (
    "import bcrypt, httpx, redis, requests, smtplib, socket, subprocess, threading, time, vendor\n"
    "from fastapi.responses import StreamingResponse\nfrom kwik.concurrency import run_blocking\n"
    "from kwik.database import after_commit\n"
)
KEPT = "import time\ndef job():\n    time.sleep(1)\ndef other():\n    time.sleep(2)\n"
SLOW = "def slow(*args):\n    time.sleep(1)\n"
A = "async def a(x):\n    "
WITH_SESSION = (
    "from sqlalchemy.ext.asyncio import AsyncSession\nasync def a(s: AsyncSession):\n    await s.run_sync({})\n"
)
ON = "@event.listens_for(Session, 'x')\ndef on(s):\n    "
ROWS = "def rows():\n    yield open('f')\n"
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
    [entry] = entries_of(tmp_path, "class H(Hook):\n    def run(self, url):\n        return requests.get(url)\n")
    message = "`requests.get` blocks the event loop: `app.m.H.run`; a library calls `app.m.H.run`"
    assert (entry.code, entry.message) == ("CV070", message)
    assert (entry.fix or "").startswith("`kwik.bridge.wait(run_blocking(requests.get, ...))` in `app.m.H.run`")


def test_event_handler(tmp_path: Path) -> None:
    """A handler of an event of SQLAlchemy that opens a file has its own code, and the call has no other entry."""
    source = "@event.listens_for(Session, 'after_flush')\ndef on_flush(session, context):\n    open('log')\n"
    [entry] = entries_of(tmp_path, source)
    assert (entry.code, entry.severity, entry.family) == ("CV071", "edit", "blocking")
    assert line_of(entry) == "def on_flush(session, context):"
    assert "`app.m.on_flush` is a handler" in entry.message
    assert entry.message.endswith(f"calls `open` (line {entry.line + 1})")
    assert "`kwik.database.after_commit(session, fn, ...)`" in (entry.fix or "")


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
    assert targets(entries_of(tmp_path, f"shared = redis.Redis()\n{A}{body}\n")) == expected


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
        "import redis.asyncio as r\ndef dep():\n    return r.Redis()\nasync def a(c=Depends(dep)):\n    c.get(1)\n",
        "def init(app):\n    app.state.r = redis.Redis()\nasync def a(request):\n    request.app.state.other.get(1)\n",
        "def init(app):\n    app.state.r = redis.Redis()\nasync def a(other):\n    other.r.get(1)\n",
        "r = redis.Redis()\nasync def a(rs):\n    return [r.get(1) for r in rs]\n",
    ],
)
def test_method_that_only_has_the_same_name(tmp_path: Path, source: str) -> None:
    """An object that is not known to be a client is not reported because of the name of its method."""
    assert entries_of(tmp_path, source) == []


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
        ("httpx.get(x)\n    httpx.Timeout(1)", ["httpx.get"]),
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
        (A + "made(lambda: time.sleep(1))\n", ["a"]),
        # A plain generator that a response or a thread reads.
        (ROWS + A + "return StreamingResponse(rows())\n", []),
        (ROWS + A + "r = rows()\n    return StreamingResponse(content=r)\n", []),
        (ROWS + A + "await run_blocking(list, rows())\n", []),
        (ROWS + A + "return made(rows())\n", ["a -> rows"]),
        ("def rows():\n    return open('f')\n" + A + "return StreamingResponse(rows())\n", ["a -> rows"]),
        # One of two definitions.
        ("if made():\n    async def a():\n        time.sleep(1)\nelse:\n    def a():\n        time.sleep(1)\n", ["a"]),
        # ``run_sync`` runs its function in the event loop.
        (SLOW + WITH_SESSION.format("slow"), ["a -> slow"]),
        (WITH_SESSION.format("lambda s: open('f')"), ["a"]),
        (
            (WITH_SESSION.format("b") + "def b(c: sqlalchemy.Connection):\n    open('f')\n"),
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


BOTH = (
    "import inspect\ndef deco(fn):\n    if inspect.iscoroutinefunction(fn):\n        async def outer():\n"
    "            return await fn()\n        return outer\n    def inner():\n        time.sleep(1)\n"
    "        return fn()\n    return inner\n"
)
ONE = "def deco(fn):\n    def inner():\n        time.sleep(1)\n        return fn()\n    return inner\n"


@pytest.mark.parametrize(
    ("source", "expected"),
    [
        (ONE + "@deco\nasync def a():\n    pass\n", ["a -> deco.<locals>.inner"]),
        (BOTH + "@deco\nasync def a():\n    pass\n", []),
        (BOTH + "@deco\ndef b():\n    pass\nasync def a():\n    b()\n", ["a -> b -> deco.<locals>.inner"]),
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
        ("class H:\n    def run(self):\n        open('f')\n", []),
        ("class H(threading.Thread):\n    def run(self):\n        open('f')\n", []),
        # The class of a client that blocks runs where it is called.
        ("class H(httpx.Client):\n    def run(self):\n        self.get(1)\n", []),
        (
            "class H(httpx.Client):\n    def run(self):\n        self.get(1)\nasync def a(h: H):\n    h.run()\n",
            ["a -> H.run"],
        ),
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


def test_override_of_a_module_that_stays_sync(tmp_path: Path) -> None:
    """What ``keep_sync`` keeps counts only when async code calls it."""
    hook = "class H(Hook):\n    def run(self):\n        open('f')\n"
    handler = "@event.listens_for(Session, 'x')\ndef on(s):\n    open('f')\n"
    assert entries_of(tmp_path, "", kept=hook + handler) == []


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


@pytest.mark.parametrize(
    ("source", "fix"),
    [
        (A + "time.sleep(1)\n", "`await run_blocking(time.sleep, ...)`"),
        (A + "redis.Redis().ping()\n", "`await run_blocking(redis.Redis().ping)`"),
        (A + "return [requests.get(u) for u in x]\n", "`await run_blocking(requests.get, ...)`"),
        (A + "with open(x) as f:\n        f.read()\n", "move the code that needs it to a function of its own"),
        (A + "smtplib.SMTP(x).send_message(x)\n", "move the code that needs it to a function of its own"),
        (A + "sorted(x, key=lambda u: requests.get(u))\n", "a lambda cannot await"),
        (A + "any(requests.get(u) for u in x)\n", "a generator expression cannot await"),
        (SLOW + A + "any(slow(u) for u in x)\n", "a generator expression cannot await"),
        (SLOW + A + "sorted(x, key=slow)\n", "`await run_blocking(sorted, ...)` in `app.m.a`"),
        (SLOW + A + "f = slow\n    sorted(x, key=slow)\n", "`await run_blocking(sorted, ...)` in `app.m.a`"),
        (
            SLOW + A + "await run_blocking(lambda: slow())\n    any(slow() for u in x)\n",
            "a generator expression cannot",
        ),
        (
            SLOW + WITH_SESSION.format("slow") + "    made(lambda: slow())\n",
            "a lambda cannot await",
        ),
        (A + "redis.Redis(\n    ).get(x)\n", "move the code that needs it to a function of its own"),
        (
            SLOW + "def b():\n    slow()\n" + A + "any(b() for u in x)\n    b()\n",
            "`await run_blocking(b)` in `app.m.a`",
        ),
        ("class C:\n    def __init__(self):\n        time.sleep(1)\n" + A + "C()\n", "`await run_blocking(C)` in"),
        (
            "class C:\n    def go(self):\n        time.sleep(1)\nasync def a(c: C):\n    c.go()\n",
            "`await run_blocking(c.go)` in `app.m.a`",
        ),
        (
            "class C:\n    @property\n    def p(self):\n        time.sleep(1)\nasync def a(c: C):\n    c.p\n",
            '`await run_blocking(getattr, ..., "p")` in `app.m.a`',
        ),
        (ROWS + A + "made(rows())\n", "`await run_blocking(list, rows(...))` in"),
        (
            "@contextmanager\ndef cm():\n    yield open('f')\n" + A + "with cm():\n        pass\n",
            "move the code that needs",
        ),
        (
            "class C:\n    def __enter__(self):\n        open('f')\n" + A + "with C():\n        pass\n",
            "move the code that needs",
        ),
        (
            f"import dataclasses as d\n@d.dataclass\nclass C:\n    def __post_init__(self):\n        open(1)\n{A}C()\n",
            "`await run_blocking(C)` in `app.m.a`",
        ),
        (ONE + "@deco\nasync def a():\n    pass\n", "give the decorator an `async def` wrapper"),
        (
            SLOW + WITH_SESSION.format("slow"),
            "`run_sync` runs its function in the event loop: `await run_blocking(...)` before or after it in `app.m.a`",
        ),
        (
            WITH_SESSION.format("lambda s: open('f')"),
            "`run_sync` runs its function in the event loop",
        ),
        (
            "class H(Hook):\n    def run(self):\n        slow()\n" + SLOW,
            "`kwik.bridge.wait(run_blocking(slow))` in `app.m.H.run`",
        ),
        (
            "class H(Hook):\n    def run(self):\n        with open('f'):\n            pass\n",
            "`kwik.bridge.wait(run_blocking(fn, ...))`",
        ),
        (f"{'r' * 61} = redis.Redis()\n{A}{'r' * 61}.get(x)\n", "move the code that needs it to a function of its own"),
    ],
)
def test_fix(tmp_path: Path, source: str, fix: str) -> None:
    """The fix is where an ``await`` can stand, and gives the thread all that has to run in it."""
    [entry] = entries_of(tmp_path, source)
    assert (entry.fix or "").startswith(fix)
    assert "`kwik.concurrency.run_blocking`" in (entry.fix or "")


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
        "@made.listens_for(Session, 'x')\ndef on(s):\n    time.sleep(1)\n",
        "def on(s):\n    time.sleep(1)\nmade.listen(Session, 'x', on)\n",
    ],
)
def test_handler_that_does_not_block(tmp_path: Path, source: str) -> None:
    """A handler without blocking calls, one that leaves them to a thread, and one of another library have no entry."""
    assert entries_of(tmp_path, source) == []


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


def test_tests_and_application_apart(tmp_path: Path) -> None:
    """A test leads to code of the tests, and not to that of the application, whose code it does not explain either."""
    files = {
        "src/app/m.py": (
            "import time\nclass Client:\n    def send(self):\n        time.sleep(1)\n"
            "def export():\n    time.sleep(2)\nasync def zoo(c: Client):\n    c.send()\n"
        ),
        "tests/test_m.py": (
            "import time\nfrom app.m import Client, export\nclass Fake(Client):\n    def send(self):\n"
            "        time.sleep(3)\ndef wait():\n    time.sleep(4)\nasync def test_a():\n    wait()\n    export()\n"
            "    Client().send()\ndef test_b():\n    time.sleep(5)\n"
        ),
    }
    analysis = analyse_(tmp_path, project(tmp_path, files))
    entries = report(analysis, analysis.facts.config)
    assert [(line_of(entry), entry.message.partition(": ")[2]) for entry in entries] == [
        ("time.sleep(1)", "`app.m.zoo` -> `app.m.Client.send`"),
        ("time.sleep(4)", "`tests.test_m.test_a` -> `tests.test_m.wait`"),
    ]


def test_client_of_a_fixture(tmp_path: Path) -> None:
    """A test gets its client from a fixture of the project."""
    files = {
        "src/app/m.py": "",
        "tests/conftest.py": "import pytest\nimport redis\n@pytest.fixture\ndef cache():\n    yield redis.Redis()\n",
        "tests/test_m.py": "async def test_a(cache):\n    cache.flushdb()\n",
    }
    analysis = analyse_(tmp_path, project(tmp_path, files))
    assert targets(report(analysis, analysis.facts.config)) == ["redis.Redis.flushdb"]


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
