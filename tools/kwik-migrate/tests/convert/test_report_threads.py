"""Tests for the report of code that counts on a thread for each request: its locks, and its values per thread."""

import re
from pathlib import Path

import pytest
from kwik_migrate.report import Entry

from .snippets import convert_files

IMPORTS = (
    "import asyncio\nimport threading\nfrom collections import defaultdict\nfrom contextlib import contextmanager\n"
    "from dataclasses import dataclass, field\nfrom fastapi import APIRouter, Depends\n"
    "from kwik.crud import crud_users\nfrom kwik.database import create_engine, create_session\n"
    "from sqlalchemy.ext.asyncio import AsyncSession\nfrom sqlalchemy.orm import Session\n"
    "router = APIRouter()\nengine = create_engine('x')\n"
)
LOCK = "LOCK = threading.Lock()\n"
LOCAL = "CURRENT = threading.local()  # CV074\n"
ROUTE = "@router.get('/')\ndef route(session: Session, name: str):\n    "
LATER = "async def later(session: AsyncSession, xs):\n    "
PAIR = "LOCK.acquire()\n    LOCK.release()\n"
MARKED = re.compile(r"# (CV\d{3})$", re.MULTILINE)


def entries_of(tmp_path: Path, source: str, **files: str) -> list[Entry]:
    """Convert a module ``app.m``, whose functions the event loop runs, twice, and return its entries."""
    others = {f"src/app/{name}.py": IMPORTS + text for name, text in files.items()}
    settings = {"pyproject.toml": '[tool.kwik-migrate]\nasync_roots = ["app.m"]\nkeep_sync = ["app.kept"]\n'}
    return convert_files(tmp_path, settings | {"src/app/m.py": IMPORTS + source} | others).entries


def marked(source: str) -> list[tuple[str, int]]:
    """Return the entries that the comments of a module announce."""
    text = IMPORTS + source
    return [(found[1], text.count("\n", 0, found.start()) + 1) for found in MARKED.finditer(text)]


def check(tmp_path: Path, source: str, **files: str) -> list[Entry]:
    """Assert that the entries of a project are those that the comments of ``app.m`` announce, and return them."""
    entries = entries_of(tmp_path, source, **files)
    assert [(entry.code, entry.line) for entry in entries] == marked(source)
    return entries


# -- locks -----------------------------------------------------------------------------------------------------


@pytest.mark.parametrize("kind", ["Lock", "RLock", "Semaphore", "BoundedSemaphore", "Condition"])
def test_a_lock_around_an_await(tmp_path: Path, kind: str) -> None:
    """The next request that takes it stops the event loop for good, or goes on as if there were none."""
    [entry] = check(
        tmp_path, f"GUARD = threading.{kind}()\n{ROUTE}with GUARD:  # CV073\n        return session.scalar(1)\n"
    )
    assert f"holds `GUARD`, a `threading.{kind}`, around the `await` in line 17" in entry.message
    assert entry.severity == "edit"
    # A thread takes these twice, and all requests have the same one.
    is_shared = kind in {"RLock", "Condition"}
    assert ("the next one takes it as well, and it keeps none of them apart" in entry.message) == is_shared
    assert ("stops the event loop" in entry.message) != is_shared


@pytest.mark.parametrize(
    "source",
    [
        # What the conversion awaits or enters, and what the source awaits already.
        f"{LOCK}{ROUTE}with LOCK:  # CV073\n        crud_users.get(entity_id=1, context=None)\n",
        f"{LOCK}{ROUTE}with LOCK:  # CV073\n        with create_session(engine) as own:\n            own.add(1)\n",
        f"{LOCK}{ROUTE}with LOCK, create_session(engine) as own:  # CV073\n        own.add(1)\n",
        f"{LOCK}{ROUTE}with LOCK:  # CV073\n        return [session.scalar(one) for one in name]\n",
        (
            f"{LOCK}{ROUTE}if name:\n        with LOCK:  # CV073\n            for _ in name:\n"
            "                session.commit()\n"
        ),
        f"{LOCK}{LATER}with LOCK:  # CV073\n        await session.commit()\n",
        f"{LOCK}{LATER}with LOCK:  # CV073\n        async with session:\n            pass\n",
        f"{LOCK}{LATER}with LOCK:  # CV073\n        async for x in xs:\n            print(x)\n",
        f"{LOCK}{LATER}with LOCK:  # CV073\n        return [x async for x in xs]\n",
        f"{LOCK}{LATER}with LOCK:  # CV073\n        await asyncio.to_thread(print, 1)\n",
        # Where the lock is.
        f"from threading import Lock\nLOCK = Lock()\n{ROUTE}with LOCK:  # CV073\n        session.commit()\n",
        f"LOCK: threading.Lock = made()\n{ROUTE}with LOCK:  # CV073\n        session.commit()\n",
        (
            "class Store:\n    _lock = threading.Lock()\n    def save(self, session: Session):\n"
            f"        with self._lock:  # CV073\n            session.commit()\n{ROUTE}Store().save(session)\n"
        ),
        (
            "class Store:\n    def __init__(self):\n        self._lock = threading.Lock()\n"
            "    def save(self, session: Session):\n        with self._lock:  # CV073\n            session.commit()\n"
            f"STORE = Store()\n{ROUTE}STORE.save(session)\n"
        ),
        (
            "class Store:\n    def __init__(self, lock: threading.Lock):\n        self.lock = lock\n"
            "    def save(self, session: Session):\n        with self.lock:  # CV073\n            session.commit()\n"
        ),
        (
            "@dataclass\nclass Store:\n    lock: object = field(default_factory=threading.Lock)\n"
            "    def save(self, session: Session):\n        with self.lock:  # CV073\n            session.commit()\n"
        ),
        # One for each key.
        f"LOCKS = defaultdict(threading.Lock)\n{ROUTE}with LOCKS[name]:  # CV073\n        session.commit()\n",
        (
            f"LOCKS = {{}}\n{ROUTE}LOCKS[name] = threading.Lock()\n    with LOCKS[name]:  # CV073\n"
            "        session.commit()\n"
        ),
        (
            "LOCKS = {}\ndef lock_of(name):\n    return LOCKS.setdefault(name, threading.Lock())\n"
            f"{ROUTE}with lock_of(name):  # CV073\n        session.commit()\n"
        ),
        # A request holds what a dependency holds while it yields.
        (
            f"{LOCK}def held(session: Session):\n    with LOCK:  # CV073\n        yield session.scalar(1)\n"
            f"{ROUTE}return name\nx = Depends(held)\n"
        ),
        (
            f"{LOCK}def held(session: Session):\n    session.commit()\n    with LOCK:  # CV073\n        yield\n"
            "x = Depends(held)\n"
        ),
        # One entry for each block.
        f"{LOCK}{ROUTE}with LOCK, threading.Lock():  # CV073\n        session.commit()\n",
        (
            f"{LOCK}{ROUTE}with LOCK:  # CV073\n        session.commit()\n        session.commit()\n"
            "    with LOCK:  # CV073\n        session.commit()\n"
        ),
    ],
)
def test_locks_around_what_awaits(tmp_path: Path, source: str) -> None:
    """One entry for each block, wherever the lock is kept and whatever is awaited in it."""
    check(tmp_path, source)


@pytest.mark.parametrize(
    "source",
    [
        f"{LOCK}{ROUTE}session.commit()\n    with LOCK:\n        print(name)\n    session.commit()\n",
        f"{LOCK}{ROUTE}with create_session(engine) as own, LOCK:\n        print(own)\n",
        f"{LOCK}{ROUTE}session.commit()\n    with LOCK:\n        async def later():\n            await made()\n",
        f"{LOCK}{ROUTE}session.commit()\n    with LOCK:\n        made(lambda: session)\n",
        f"LOCK = asyncio.Lock()\n{LATER}async with LOCK:\n        await session.commit()\n",
        f"{LATER}with made():\n        await session.commit()\n",
        f"import multiprocessing\nLOCK = multiprocessing.Lock()\n{LATER}with LOCK:\n        await session.commit()\n",
        # Python does not run what is quoted.
        f"{LOCK}{ROUTE}x: 'LOCK.acquire()' = name\n    session.commit()\n    LOCK.release()\n",
        # A generator that stays sync holds it while nothing awaits, or not around its ``yield``.
        (
            f"{LOCK}@contextmanager\ndef held():\n    with LOCK:\n        print(1)\n    yield\n"
            f"{ROUTE}with held():\n        session.commit()\n"
        ),
        f"{LOCK}@contextmanager\ndef held():\n    with LOCK:\n        yield\n{ROUTE}with held():\n        print(1)\n",
    ],
)
def test_locks_around_what_does_not_await(tmp_path: Path, source: str) -> None:
    """Nothing else runs in the event loop as long as the block does, so it is as right as in a thread."""
    check(tmp_path, source)


def test_locks_of_code_that_stays_sync(tmp_path: Path) -> None:
    """A script, a task and a thread wait for the lock as before."""
    source = (
        f"import celery\n{LOCK}def load():\n    with LOCK:\n        with Session(old) as own:\n"
        "            own.scalar(1)\n"
        "old = made()\n@celery.shared_task\ndef task():\n    with LOCK:\n        load()\n"
        f"{LATER}await asyncio.to_thread(load)\n"
    )
    kept = f"{LOCK}def main():\n    with LOCK:\n        with Session(made()) as own:\n            own.commit()\n"
    assert "CV073" not in {entry.code for entry in entries_of(tmp_path, source, kept=kept)}


def test_a_lock_of_another_module(tmp_path: Path) -> None:
    """It is followed through imports, and the entry says where it is made."""
    state = f"from app.locks import LOCK as GUARD\n{ROUTE}with GUARD:  # CV073\n        session.commit()\n"
    [entry] = check(tmp_path, state, locks=LOCK)
    assert "in line 13 of `app.locks`" in (entry.fix or "")


@pytest.mark.parametrize(
    "source",
    [
        (
            f"{LOCK}{ROUTE}LOCK.acquire()  # CV073\n    try:\n        session.commit()\n"
            "    finally:\n        LOCK.release()\n"
        ),
        f"{LOCK}{ROUTE}if LOCK.acquire(timeout=1):  # CV073\n        session.commit()\n        LOCK.release()\n",
        # Nobody waits for it, or nothing awaits as long as it is held.
        f"{LOCK}{ROUTE}if LOCK.acquire(blocking=False):\n        session.commit()\n        LOCK.release()\n",
        f"{LOCK}{ROUTE}if LOCK.acquire(False):\n        session.commit()\n        LOCK.release()\n",
        f"{LOCK}{ROUTE}session.commit()\n    LOCK.acquire()\n    LOCK.release()\n    session.commit()\n",
        f"LOCK = asyncio.Lock()\n{LATER}await LOCK.acquire()\n    await session.commit()\n    LOCK.release()\n",
        # Two pairs, of which one may have a way out before something awaits.
        (f"{LOCK}{ROUTE}{PAIR}    LOCK.acquire()  # CV073\n    session.commit()\n    LOCK.release()\n    {PAIR}"),
        f"{LOCK}{ROUTE}{PAIR}    session.commit()\n    {PAIR}",
        f"{LOCK}{ROUTE}{PAIR}    session.commit()\n    if LOCK.acquire(blocking=False):\n        LOCK.release()\n",
        (
            f"{LOCK}{ROUTE}LOCK.acquire()  # CV073\n    if name:\n        LOCK.release()\n        return\n"
            f"    session.commit()\n    LOCK.release()\n    {PAIR}"
        ),
        # One that its thread takes twice.
        (
            f"LOCK = threading.RLock()\n{ROUTE}LOCK.acquire()  # CV073\n    session.commit()\n    LOCK.acquire()\n"
            "    LOCK.release()\n    LOCK.release()\n"
        ),
    ],
)
def test_locks_that_are_acquired(tmp_path: Path, source: str) -> None:
    """What the function awaits before it releases the lock counts as what a block has."""
    check(tmp_path, source)


def test_a_context_manager_that_holds_a_lock(tmp_path: Path) -> None:
    """It holds it for the block of the code that enters it, which is where something awaits."""
    source = (
        f"{LOCK}@contextmanager\ndef held():\n    with LOCK:  # CV073\n        yield\n"
        f"{ROUTE}with held():\n        session.commit()\n"
    )
    [entry] = check(tmp_path, source)
    assert "around the block of `app.m.route`, which awaits in line 21" in entry.message
    assert "make `app.m.held` an `@asynccontextmanager`" in (entry.fix or "")


HOLDS = (
    "@contextmanager\ndef held():\n    if not LOCK.acquire(timeout=5):{}\n        raise TimeoutError\n"
    "    try:\n        {}\n    finally:\n        LOCK.release()\n    {}\n"
)


def test_a_context_manager_that_acquires_a_lock(tmp_path: Path) -> None:
    """It is written like this for the limit, and holds the lock around the block all the same."""
    source = f"{LOCK}{HOLDS.format('  # CV073', 'yield', 'print(1)')}{ROUTE}with held():\n        session.commit()\n"
    [entry] = check(tmp_path, source)
    assert (
        "holds `LOCK`, a `threading.Lock`, around the block of `app.m.route`, which awaits in line 26" in entry.message
    )
    assert "`await asyncio.wait_for(LOCK.acquire(), 5)`" in (entry.fix or "")
    assert (entry.fix or "").endswith("make `app.m.held` an `@asynccontextmanager`")


@pytest.mark.parametrize(
    ("inside", "after", "block"), [("print(1)", "yield", "session.commit()"), ("yield", "print(1)", "print(1)")]
)
def test_a_context_manager_that_acquires_a_lock_and_is_right(
    tmp_path: Path, inside: str, after: str, block: str
) -> None:
    """It gives the lock back before it yields, or nothing awaits in the block."""
    source = f"{LOCK}{HOLDS.format('', inside, after)}{ROUTE}with held():\n        {block}\n    session.commit()\n"
    check(tmp_path, source)


GUARD = (
    "class Guard:\n    def __init__(self):\n        self.lock = threading.Lock()\n    def __enter__(self):\n"
    "        self.lock.acquire(){}\n    def __exit__(self, *_):\n        self.lock.release()\n"
)
RELEASED = GUARD.format("\n        self.lock.release()").rpartition("self.lock")[0] + "pass\n"


def test_an_object_that_holds_a_lock(tmp_path: Path) -> None:
    """It takes the lock when ``with`` enters it, and the block is that of other code."""
    source = GUARD.format("  # CV073")
    route = f"{ROUTE}with GUARD:\n        session.commit()\n"
    [entry] = check(tmp_path / "first", f"{source}GUARD = Guard()\n{route}")
    assert "`app.m.Guard.__enter__` holds `self.lock`, a `threading.Lock`, around the block of `app.m.route`, " in (
        entry.message
    )
    assert "write `__aenter__` and `__aexit__` in the place of `app.m.Guard.__enter__` and `__exit__`" in (
        entry.fix or ""
    )
    check(tmp_path / "again", f"{source}class Own(Guard): ...\n{route.replace('GUARD', 'Own()')}")


@pytest.mark.parametrize(
    "source",
    [
        # Nothing awaits in the block, or the lock is released before it.
        f"{GUARD.format('')}{ROUTE}with Guard():\n        print(name)\n    session.commit()\n",
        f"{RELEASED}{ROUTE}with Guard():\n        session.commit()\n",
    ],
)
def test_objects_that_hold_no_lock_while_something_awaits(tmp_path: Path, source: str) -> None:
    """The next request finds the lock free."""
    check(tmp_path, source)


UOW = (
    "{lock}class Uow:\n    def __init__(self, session: AsyncSession):\n        self.session = session\n"
    "    async def __aenter__(self):\n        {enter}\n        return self\n"
    "    async def __aexit__(self, *_):\n        {leave}\n    async def number(self):\n"
    "        return await self.session.scalar(1)\n    def add(self, x):\n        self.session.add(x)\n"
)
UOW_ROUTE = (
    "@router.get('/')\nasync def route(session: AsyncSession):\n    async with Uow(session) as uow:\n        {}\n"
)
TAKE, COMMIT = "LOCK.acquire()  # CV073", "await self.session.commit()\n        LOCK.release()"


@pytest.mark.parametrize("lock", [LOCK, LOCK.replace("Lock", "RLock")])
@pytest.mark.parametrize(
    ("enter", "leave", "block", "where"),
    [
        (TAKE, "LOCK.release()", "return await uow.number()", "around the block of `app.m.route`, which awaits"),
        (TAKE, COMMIT, "uow.add(1)", "around the `await` in line {} of `app.m.Uow.__aexit__`"),
        (TAKE, COMMIT, "return await uow.number()", "around the block of `app.m.route`, which awaits"),
        (
            f"{TAKE}\n        await self.session.flush()",
            "LOCK.release()",
            "uow.add(1)",
            "around the `await` in line {}",
        ),
    ],
)
@pytest.mark.parametrize("start", ["async with", "with"])
def test_a_lock_between_the_start_and_the_end_of_async_with(  # noqa: PLR0913, PLR0917
    tmp_path: Path, lock: str, enter: str, leave: str, block: str, where: str, start: str
) -> None:
    """
    The object has the lock while the block runs, and until it gives it back: the advice for ``with`` leads there.

    The conversion that writes the ``async with`` says so already.
    """
    source = UOW.format(lock=lock, enter=enter, leave=leave) + UOW_ROUTE.format(block).replace("async with", start)
    [entry] = check(tmp_path, source)
    awaits = (IMPORTS + source).splitlines()
    line = next((n for n, text in enumerate(awaits, 1) if "commit()" in text or "flush()" in text), 0)
    assert f"`app.m.Uow.__aenter__` holds `LOCK`, a `threading.{lock[17:-3]}`" in entry.message
    assert where.format(line) in entry.message
    assert (entry.fix or "").startswith("make it an `asyncio.Lock`, once, in line ")
    assert "or with `await LOCK.acquire()`" in (entry.fix or "")


@pytest.mark.parametrize(
    ("lock", "enter", "leave", "block"),
    [
        ("LOCK = asyncio.Lock()\n", "await LOCK.acquire()", COMMIT, "return await uow.number()"),
        (LOCK, "LOCK.acquire()", "LOCK.release()\n        await self.session.commit()", "uow.add(1)"),
        (LOCK, "LOCK.acquire()\n        LOCK.release()", COMMIT, "return await uow.number()"),
        (LOCK, "await self.session.flush()\n        LOCK.acquire()", "LOCK.release()", "uow.add(1)"),
    ],
)
def test_a_lock_that_async_with_may_have(tmp_path: Path, lock: str, enter: str, leave: str, block: str) -> None:
    """It is one of ``asyncio``, or nothing awaits as long as it is taken."""
    check(tmp_path, UOW.format(lock=lock, enter=enter, leave=leave) + UOW_ROUTE.format(block))


@pytest.mark.parametrize("holder", ["request.app.state", "router.state"])
def test_a_lock_in_the_state_of_the_application(tmp_path: Path, holder: str) -> None:
    """Nothing shows what the object is, and the name of what is in its state does."""
    route = f"{ROUTE.replace('name: str', 'request')}with {holder}.lock:  # CV073\n        session.commit()\n"
    [entry] = check(tmp_path / "first", route, main="app = made()\napp.state.lock = threading.Lock()\n")
    assert "in line 14 of `app.main`" in (entry.fix or "")
    route = route.replace("  # CV073", "")
    check(tmp_path / "name", route, main="app = made()\napp.state.block = threading.Lock()\n")
    check(
        tmp_path / "object", route.replace("state", "other"), main="app = made()\napp.other.lock = threading.Lock()\n"
    )


@pytest.mark.parametrize(
    ("body", "main"),
    [
        ("lock = request.app.state.lock\n    with lock:  # CV073\n        ", "app.state.lock = threading.Lock()"),
        ("with request.app.state.locks['a']:  # CV073\n        ", "app.state.locks = defaultdict(threading.Lock)"),
        ("with request.app.state.locks['a']:  # CV073\n        ", "app.state.locks['a'] = threading.Lock()"),
        (
            "with request.app.state.locks.setdefault('a', threading.Lock()):  # CV073\n        ",
            "app.state.locks = {}",
        ),
        # The locks of ``asyncio`` in the state of a request.
        ("async with request.state.lock:\n        ", "app.state.lock = threading.Lock()"),
        ("await request.state.lock.acquire()\n    ", "app.state.lock = threading.Lock()"),
    ],
)
def test_ways_to_a_lock_in_the_state(tmp_path: Path, body: str, main: str) -> None:
    """A variable has it, or it is one of several; and what is awaited is none of ``threading``."""
    release = "await session.commit()\n    request.state.lock.release()\n"
    route = f"async def route(session: AsyncSession, request):\n    {body}{release}"
    check(tmp_path, route, main=f"app = made()\n{main}\n")


def test_a_context_manager_with_a_lock_that_a_script_uses_too(tmp_path: Path) -> None:
    """What awaits in the block of a script stops no request."""
    source = (
        f"{LOCK}@contextmanager\ndef held():\n    with LOCK:\n        yield\n{LATER}with held():\n        print(1)\n"
        f"async def main():\n    with held():\n        await crud_users.get(entity_id=1, context=None)\n"
    )
    settings = {"pyproject.toml": "", "src/app/cli.py": "import asyncio\nfrom app.m import main\nasyncio.run(main())\n"}
    assert convert_files(tmp_path, settings | {"src/app/m.py": IMPORTS + source}).entries == []


BUMP = "def bump():\n    with LOCK:\n        print(1)\n"
HELD = f"{ROUTE}with LOCK:  # CV073\n        session.commit()\n"
BESIDE = (
    "make an `asyncio.{}` beside it, once; hold that around the whole block, with `async with`, wherever a coroutine "
    "takes this one, and this one inside it only around code that awaits nothing: {} it outside the event loop, where "
    "an `asyncio.{}` does not work"
)
TOGETHER = (
    "; what this one guards can change between two such blocks, so do in one what belongs together, as to read a list "
    "and to clear it"
)


@pytest.mark.parametrize(
    ("before", "after", "fix"),
    [
        (LOCK, "", "make it an `asyncio.Lock`, once, in line 13, and take it with `async with` wherever it is used"),
        ("LOCK = threading.RLock()\n", "", "code that holds it cannot take it again"),
        ("LOCK = threading.Condition()\n", "", "await its `wait()`"),
        ("LOCK = threading.Semaphore(2)\n", "", "make it an `asyncio.Semaphore`"),
        # An ``asyncio.Lock`` is only for coroutines.
        (LOCK, f"{BUMP}{LATER}bump()\n", "make `app.m.bump` `async def`, and await what calls it"),
        (LOCK, f"@router.get('/n')\n{BUMP}", "make `app.m.bump` `async def`, and await what calls it"),
        (LOCK, f"{BUMP}threading.Thread(target=bump).start()\n", BESIDE.format("Lock", "`app.m.bump` takes", "Lock")),
        (LOCK, f"{BUMP}{LATER}await asyncio.to_thread(bump)\n", BESIDE.format("Lock", "`app.m.bump` takes", "Lock")),
        (
            LOCK,
            f"{BUMP}{BUMP.replace('bump', 'again')}threading.Thread(target=bump).start()\npool.submit(again)\n",
            BESIDE.format("Lock", "`app.m.bump` and `app.m.again` take", "Lock"),
        ),
        (
            "LOCK = threading.Semaphore(2)\n",
            f"{BUMP}threading.Thread(target=bump).start()\n",
            BESIDE.format("Semaphore", "`app.m.bump` takes", "Semaphore"),
        ),
        (
            "LOCK = threading.RLock()\n",
            f"{BUMP}threading.Thread(target=bump).start()\n",
            BESIDE.format("Lock", "`app.m.bump` takes", "Lock")
            + "; code that holds it cannot take it again"
            + TOGETHER,
        ),
    ],
)
def test_what_to_do_about_a_lock(tmp_path: Path, before: str, after: str, fix: str) -> None:
    """The one of ``asyncio`` takes its place, unless a thread takes it as well."""
    source = before + HELD + after
    entries = [entry for entry in entries_of(tmp_path, source) if entry.code == "CV073"]
    assert [("CV073", entry.line) for entry in entries] == marked(source)
    assert fix in (entries[0].fix or "")


def test_a_lock_that_a_route_of_its_own_takes(tmp_path: Path) -> None:
    """A route that awaits nothing stays in a thread, and so does the method that it calls."""
    source = (
        "class Numbers:\n    def __init__(self):\n        self._lock = threading.Lock()\n"
        "    def next(self, session: Session):\n        with self._lock:  # CV073\n            session.commit()\n"
        "    def peek(self):\n        with self._lock:\n            return 1\n"
        f"NUMBERS = Numbers()\n{ROUTE}NUMBERS.next(session)\n"
        "@router.get('/n')\ndef peek():\n    return NUMBERS.peek()\n"
    )
    settings = {"pyproject.toml": "", "src/app/m.py": IMPORTS + source}
    [entry] = convert_files(tmp_path, settings).entries
    assert ("CV073", entry.line) == marked(source)[0]
    assert entry.fix == BESIDE.format("Lock", "`app.m.Numbers.peek` takes", "Lock") + TOGETHER


TAKES = {
    "a function": "def add():\n    with LOCK:\n        print(1)\n",
    "a context manager": (
        "@contextmanager\ndef held():\n    with LOCK:\n        yield\ndef add():\n    with held():\n        print(1)\n"
    ),
    "an object": (
        "class Guard:\n    def __enter__(self):\n        LOCK.acquire()\n    def __exit__(self, *_):\n"
        "        LOCK.release()\ndef add():\n    with Guard():\n        print(1)\n"
    ),
}


@pytest.mark.parametrize(("way", "name"), [*zip(TAKES, ["add", "held", "Guard.__enter__"], strict=True)])
@pytest.mark.parametrize("start", ["threading.Thread(target=work).start()", "pool.submit(work)"])
def test_a_lock_of_what_a_thread_and_a_coroutine_call(tmp_path: Path, way: str, name: str, start: str) -> None:
    """The thread calls what takes the lock and cannot await it, whatever else calls it."""
    source = f"{LOCK}{HELD}{TAKES[way]}def work():\n    add()\n{start}\n{LATER}add()\n"
    [entry] = [one for one in entries_of(tmp_path, source) if one.code == "CV073"]
    assert entry.fix == BESIDE.format("Lock", f"`app.m.{name}` takes", "Lock") + TOGETHER


def test_a_lock_of_a_thread_that_the_conversion_replaces(tmp_path: Path) -> None:
    """A coroutine takes the place of the thread, and what it calls runs in the event loop."""
    load = "def load(session: Session):\n    session.commit()\n    bump()\n"
    source = f"{LOCK}{HELD}{BUMP}{load}{LATER}await asyncio.to_thread(load, session)\n"
    [entry] = [one for one in entries_of(tmp_path, source) if one.code == "CV073"]
    assert "make `app.m.bump` `async def`" in (entry.fix or "")


WAIT_FOR = (
    ", or here with `await asyncio.wait_for(LOCK.acquire(), {})`, which raises `TimeoutError` where this gives `False`"
)


@pytest.mark.parametrize(
    ("arguments", "how"),
    [
        ("", ", or with `await LOCK.acquire()`"),
        ("timeout=-1", ", or with `await LOCK.acquire()`"),
        ("timeout=None", ", or with `await LOCK.acquire()`"),
        ("timeout=5", WAIT_FOR.format("5")),
        ("True, 0.5", WAIT_FOR.format("0.5")),
        ("timeout=len(name)", WAIT_FOR.format("len(name)")),
    ],
)
def test_how_to_acquire_a_lock(tmp_path: Path, arguments: str, how: str) -> None:
    """The one of ``asyncio`` takes no time to wait for it."""
    source = f"{LOCK}{ROUTE}if LOCK.acquire({arguments}):  # CV073\n        session.commit()\n        LOCK.release()\n"
    [entry] = check(tmp_path, source)
    assert (entry.fix or "").endswith(f"take it with `async with` wherever it is used{how}")


# -- values per thread -----------------------------------------------------------------------------------------


@pytest.mark.parametrize(
    "source",
    [
        f"{LOCAL}{ROUTE}CURRENT.name = name\n    session.commit()\n    return CURRENT.name\n",
        f"{LOCAL}{LATER}CURRENT.name = xs\n",
        f"{LOCAL}{LATER}CURRENT.names.append(xs)\n",
        f"{LOCAL}{LATER}del CURRENT.name\n",
        f"{LOCAL}{LATER}return getattr(CURRENT, 'name', None)\n",
        f"{LOCAL}{LATER}setattr(CURRENT, 'name', xs)\n",
        f"{LOCAL}{LATER}CURRENT.__dict__.clear()\n",
        f"{LOCAL}{LATER}return [x for x in xs if x == CURRENT.name]\n",
        # In a function that a coroutine calls.
        f"{LOCAL}def set_name(name):\n    CURRENT.name = name\n{LATER}set_name(xs)\n",
        f"from threading import local\nCURRENT = local()  # CV074\n{LATER}CURRENT.name = xs\n",
        f"CURRENT: threading.local = threading.local()  # CV074\n{LATER}CURRENT.name = xs\n",
        # In a class, and in an object.
        (
            "class Store:\n    _local = threading.local()  # CV074\n    async def name(self):\n"
            "        return self._local.name\n"
        ),
        f"class Store:\n    local = threading.local()  # CV074\n{LATER}Store.local.name = xs\n",
        (
            "class Store:\n    def __init__(self):\n        self._local = threading.local()  # CV074\n"
            "    async def name(self):\n        return self._local.name\n"
        ),
        # A class with that base.
        (f"class State(threading.local):\n    name = None\nSTATE = State()  # CV074\n{LATER}STATE.name = xs\n"),
        (
            "class State(threading.local):\n    def set(self, name):\n        self.name = name\n"
            f"STATE = State()  # CV074\n{LATER}STATE.set(xs)\n"
        ),
        # One entry for each variable, whatever uses it.
        (
            f"{LOCAL}OTHER = threading.local()  # CV074\n{LATER}CURRENT.name = OTHER.name\n    CURRENT.x = 1\n"
            f"{LATER.replace('later', 'again')}CURRENT.name = OTHER.name\n"
        ),
    ],
)
def test_values_per_thread(tmp_path: Path, source: str) -> None:
    """All requests share the thread of the event loop, and so what it has there."""
    check(tmp_path, source)


@pytest.mark.parametrize(
    "source",
    [
        f"CURRENT = threading.local()\n{LATER}await session.commit()\n",
        "CURRENT = threading.local()\nCURRENT.name = 1\n",
        f"from contextvars import ContextVar\nNAME = ContextVar('name')\n{LATER}NAME.set(xs)\n    NAME.get()\n",
        # In a thread, as before.
        (
            "CURRENT = threading.local()\ndef load(name):\n    CURRENT.name = name\n"
            f"{LATER}await asyncio.to_thread(load, xs)\n"
        ),
        "CURRENT = threading.local()\n@router.get('/n')\ndef name(name: str):\n    CURRENT.name = name\n",
        # One of each call, and another object of the same name.
        f"{LATER}current = threading.local()\n    current.name = xs\n",
        f"CURRENT = threading.local()\n{LATER}CURRENT = made()\n    CURRENT.name = xs\n",
    ],
)
def test_values_per_thread_that_no_coroutine_uses(tmp_path: Path, source: str) -> None:
    """What stays in a thread of its own is right."""
    check(tmp_path, source)


def test_values_per_thread_of_code_that_stays_sync(tmp_path: Path) -> None:
    """A script and a task have their thread for themselves."""
    code = "CURRENT = threading.local()\ndef main():\n    CURRENT.name = 1\n"
    task = "import celery\nSTATE = threading.local()\n@celery.shared_task\ndef task():\n    STATE.name = 1\n"
    assert entries_of(tmp_path, task, kept=code) == []


def test_a_value_per_thread_of_another_module(tmp_path: Path) -> None:
    """The entry is where the variable is made, and names what uses it, also under another name."""
    source = (
        f"from app import state\nfrom app.state import CURRENT as NOW\n{LATER}NOW.user_id = xs\n"
        "async def read():\n    return state.CURRENT.user_id\n"
    )
    [entry] = entries_of(tmp_path, source, state="CURRENT = threading.local()\n")
    assert (entry.code, entry.severity, entry.path.name, entry.line) == ("CV074", "edit", "state.py", 13)
    assert "`app.m.later` and `app.m.read` use it in the event loop" in entry.message
    assert 'current_user_id = ContextVar("current_user_id", default=None)' in (entry.fix or "")
    assert "; set it in an `async def` function: what a `def` dependency sets is lost; " in (entry.fix or "")
    assert (entry.fix or "").endswith("; for what requests may share, such as a client, a plain variable is enough")
