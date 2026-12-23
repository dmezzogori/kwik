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
    """The next request that takes it stops the event loop, which then never gets back to what holds it."""
    [entry] = check(
        tmp_path, f"GUARD = threading.{kind}()\n{ROUTE}with GUARD:  # CV073\n        return session.scalar(1)\n"
    )
    assert f"holds `GUARD`, a `threading.{kind}`, around the `await` in line 17" in entry.message
    assert entry.severity == "edit"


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
        # A generator that stays sync holds it while nothing awaits.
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
    assert "around its `yield`, and `app.m.route` awaits in the block, in line 21" in entry.message
    assert "make `app.m.held` an `@asynccontextmanager`" in (entry.fix or "")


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
        (LOCK, f"{BUMP}threading.Thread(target=bump).start()\n", "hold the lock around the rest alone: `app.m.bump`"),
        (
            LOCK,
            f"{BUMP}{LATER}await asyncio.to_thread(bump)\n",
            "take what is awaited out of the block, and hold the lock around the rest alone: `app.m.bump` takes it",
        ),
    ],
)
def test_what_to_do_about_a_lock(tmp_path: Path, before: str, after: str, fix: str) -> None:
    """The one of ``asyncio`` takes its place, unless a thread takes it as well."""
    source = before + HELD + after
    entries = [entry for entry in entries_of(tmp_path, source) if entry.code == "CV073"]
    assert [("CV073", entry.line) for entry in entries] == marked(source)
    assert fix in (entries[0].fix or "")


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
