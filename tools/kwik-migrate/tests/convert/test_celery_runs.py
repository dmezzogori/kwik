"""
The split tasks at work, with a stand-in for Celery, kwik and its runner.

Each does what the task did before: the same steps in the same order, the same end of its transaction, and the same
result or exception.
"""

import asyncio
import importlib
import re
import sys
import warnings
from collections.abc import AsyncIterator, Callable, Coroutine, Iterable, Iterator
from contextlib import AbstractContextManager, asynccontextmanager, contextmanager, nullcontext
from copy import copy
from dataclasses import dataclass, field
from functools import partial
from pathlib import Path
from textwrap import indent
from types import ModuleType, SimpleNamespace
from unittest.mock import patch

import pytest
from kwik_migrate.convert.analysis import Analysis
from kwik_migrate.convert.tasks import Task
from kwik_migrate.report import Entry

from . import test_analysis_random as projects
from .conftest import write_files
from .snippets import convert_files
from .test_celery import CIRCLES, ENGINE, GET, HEADER, NO_CIRCLES, SHAPES, SUPPORT, TASK, with_runner


@dataclass
class Stage:
    """What the modules of a project import, of 1.x or of 2.0, with a note of what is done."""

    is_new: bool
    fails: bool = False
    """Whether ``flush`` raises."""
    done: list[object] = field(default_factory=list)
    settings: set[object] = field(default_factory=set)
    """Those of the engines that its sessions had, as they were then."""
    is_running: bool = False

    @contextmanager
    def scope(self, *, commit: bool) -> Iterator[None]:
        """Note how a transaction ends."""
        self.done.append("begin")
        try:
            yield
            if commit:
                self.done.append("commit")
        except ValueError:
            self.done.append("rollback")
            raise
        finally:
            self.done.append("end")

    def flush(self) -> None:
        """Note it, and fail when asked to."""
        self.done.append("flush")
        if self.fails:
            raise ValueError

    def get(self, **_: object) -> int:
        """Note a call of kwik."""
        self.done.append("get")
        return 1

    async def get_async(self, **_: object) -> int:
        """Note a call of kwik that has been awaited."""
        return self.get()

    def log(self, what: object) -> AbstractContextManager[None]:
        """Note a call of the task, and give something to enter."""
        self.done.append(what if isinstance(what, str | int | list) else "object")
        return nullcontext()

    @contextmanager
    def lock(self, key: object) -> Iterator[object]:
        """Note when it is taken and given back."""
        self.done.append(("lock", key))
        yield key
        self.done.append(("free", key))

    @contextmanager
    def session_scope(self, *, session: "Session", commit: bool = False) -> Iterator["Session"]:
        """Give the session, as kwik does."""
        self.settings.add(copy(session.settings))
        with self.scope(commit=commit):
            yield session

    def modules(self) -> dict[str, dict[str, object]]:
        """Return the content of the modules outside the project."""
        database = {
            "create_engine": lambda settings: SimpleNamespace(settings=settings, dispose=lambda: None),
            "create_session": partial(Session, self),
            "session_scope": self.session_scope,
        }
        return {
            "celery": {"Celery": lambda _: SimpleNamespace(task=task), "shared_task": None},
            "kwik": {},
            "kwik.crud": {"crud_users": SimpleNamespace(get=self.get_async if self.is_new else self.get)},
            "kwik.database": database,
            "kwik.runner": {"AsyncRunner": partial(Runner, self)},
            "sqlalchemy": {"Engine": object},
            "sqlalchemy.orm": {"Session": object},
            "sqlalchemy.ext": {},
            "sqlalchemy.ext.asyncio": {"AsyncSession": object},
            "vendor": {"Report": Report, "Settings": Settings, "audit": None, "lock": self.lock, "log": self.log},
        }


@dataclass(unsafe_hash=True)
class Settings:
    """The settings of a project."""

    url: str = "own"

    def use(self, url: str) -> None:
        """Take another database."""
        self.url = url


class Report:
    """What a library does with a session, without awaiting it."""

    def __init__(self, session: "Session | None" = None) -> None:
        """Take a session."""
        self.session = session

    def run(self) -> None:
        """Use it."""
        self.session.flush()


def task(function: Callable[..., object]) -> Callable[..., object]:
    """Return a task that can be put in a signature, which runs it when it is called."""
    vars(function)["s"] = partial(partial, function)
    return function


class NotAwaitedError(AssertionError):
    """A task has made a coroutine that nothing awaited."""


class Session:
    """A session of 1.x."""

    def __init__(self, stage: Stage, engine: SimpleNamespace) -> None:
        """Take an engine."""
        self.settings = engine.settings
        self.flush, self.delete = stage.flush, stage.log

    def get(self, _: object, number: int) -> int:
        """Return the number."""
        return number

    def begin_nested(self) -> AbstractContextManager[None]:
        """Return something to enter."""
        return nullcontext()

    def rollback(self) -> None:
        """Do nothing: the transaction has ended."""

    def close(self) -> None:
        """Do nothing."""


class AsyncSession:
    """A session of 2.0."""

    def __init__(self, stage: Stage) -> None:
        """Take what notes the calls."""
        self.stage = stage

    async def flush(self) -> None:
        """Note it."""
        self.stage.flush()

    async def delete(self, what: object) -> None:
        """Note what."""
        self.stage.log(what)

    async def get(self, _: object, number: int) -> int:
        """Return the number."""
        return number

    @asynccontextmanager
    async def begin_nested(self) -> AsyncIterator[None]:
        """Give nothing."""
        yield


class Runner:
    """Runs one coroutine at a time, and gives a session only to what it runs."""

    def __init__(self, stage: Stage, make_settings: Callable[[], object]) -> None:
        """Take the settings of the application."""
        self.stage, self.make_settings = stage, make_settings

    def run(
        self, function: Callable[..., Coroutine[object, object, object]], /, *args: object, **kwargs: object
    ) -> object:
        """Run a coroutine function."""
        assert not self.stage.is_running
        self.stage.is_running = True
        try:
            return asyncio.run(function(*args, **kwargs))
        finally:
            self.stage.is_running = False

    @asynccontextmanager
    async def transaction(self, *, commit: bool = True) -> AsyncIterator[AsyncSession]:
        """Give a session."""
        assert self.stage.is_running
        self.stage.settings.add(copy(self.make_settings()))
        with self.stage.scope(commit=commit):
            yield AsyncSession(self.stage)


@contextmanager
def on(stage: Stage, root: Path) -> Iterator[None]:
    """Let the project at ``root`` be imported with what ``stage`` has."""
    contents = stage.modules()
    modules = {name: ModuleType(name) for name in contents}
    for name, content in contents.items():
        vars(modules[name]).update(content)
    with patch.dict(sys.modules, modules), patch.object(sys, "path", [str(root / "src"), *sys.path]):
        for name in [name for name in sys.modules if name.partition(".")[0] == "app"]:
            del sys.modules[name]
        importlib.invalidate_caches()
        yield


def outcome(root: Path, stage: Stage, *args: object, **kwargs: object) -> tuple[object, list[object], set[object]]:
    """Return what the task of a project gives or raises, what it has done, and the settings of its engines."""
    with on(stage, root), warnings.catch_warnings(record=True) as unawaited:
        warnings.simplefilter("always")
        task = importlib.import_module("app.tasks").t
        try:
            result = task(*args, **kwargs)
        except ValueError as error:
            result = repr(error)
    if unawaited:
        raise NotAwaitedError([str(warning.message) for warning in unawaited])
    return result, stage.done, stage.settings


@pytest.mark.parametrize("fails", [False, True])
@pytest.mark.parametrize("name", SHAPES)
def test_a_split_task_does_what_it_did(tmp_path: Path, name: str, *, fails: bool) -> None:
    """Whatever the task is given, and whether or not its transaction fails."""
    source, _ = SHAPES[name]
    files = SUPPORT | {"src/app/tasks.py": f"{HEADER}@queue.task\ndef t(x):\n{source}"}
    write_files(tmp_path / "old", files)
    convert_files(tmp_path / "new", files)
    for given in ([], [1, 2]):
        before = outcome(tmp_path / "old", Stage(is_new=False, fails=fails), given)
        assert outcome(tmp_path / "new", Stage(is_new=True, fails=fails), given) == before


CONFIG, JOBS, TASKS = "src/app/config.py", "src/app/jobs.py", "src/app/tasks.py"
IN_THREAD = "from concurrent.futures import ThreadPoolExecutor\nfrom threading import Thread, Timer\n"
OWN = TASK.replace(GET, "log('get')")
"""A task that a worker can still run when it is left, since no function of kwik in it has become a coroutine."""
STORE = "        def store(n=0):\n            db.flush()\n            log(n)\n"
DELETES = (
    "from functools import partial\nfrom sqlalchemy.orm import Session\n"
    "def delete(session: Session, n=0):\n    session.delete(n)\n"
    "class Rows:\n    def __init__(self, session: Session):\n        self.session = session\n"
    f"    def delete(self, n):\n        self.session.delete(n)\n{OWN}"
)
LEAVES = {
    "a function in a thread": (
        f"{IN_THREAD}{OWN}{STORE}        own = Thread(target=store)\n        own.start()\n        own.join()\n"
    ),
    "a function in a pool": f"{IN_THREAD}{OWN}{STORE}        ThreadPoolExecutor().submit(store, 1).result()\n",
    "a function in a timer": (
        f"{IN_THREAD}{OWN}{STORE}        own = Timer(0, store)\n        own.start()\n        own.join()\n"
    ),
    "a function that is given away": f"{OWN}{STORE}        list(map(store, x))\n",
    "a method in a variable": f"{OWN}        run = db.flush\n        run()\n",
    "a method that is given away": f"{OWN}        list(map(db.delete, x))\n",
    "a method of an object with the session": f"{DELETES}        list(map(Rows(db).delete, x))\n",
    "a method of such an object in a pool": (
        f"{IN_THREAD}{DELETES}        rows = Rows(db)\n        list(ThreadPoolExecutor().map(rows.delete, x))\n"
    ),
    "a function with a part of its arguments": f"{DELETES}        list(map(partial(delete, db), x))\n",
    "a session in a list": f"{DELETES}        list(map(delete, [db]))\n",
    "a session in a list for a pool": (
        f"{IN_THREAD}{DELETES}        list(ThreadPoolExecutor().map(delete, [db, db], x))\n"
    ),
    **{
        f"a session for each call of a pool: {given}": (
            f"{IN_THREAD}from itertools import repeat\n{DELETES}        with ThreadPoolExecutor(1) as pool:\n"
            f"            list(pool.map(delete, {given}, x))\n"
        )
        for given in ("repeat(db)", "[db for _ in x]", "(db for _ in x)")
    },
    "a session for each call of a function": (
        f"from itertools import repeat, starmap\n{DELETES}        list(starmap(delete, zip(repeat(db), x)))\n"
    ),
    "an object with the session for each call of a pool": (
        f"{IN_THREAD}from itertools import repeat\n{DELETES}        repeated = repeat(Rows(db))\n"
        "        list(ThreadPoolExecutor().map(Rows.delete, repeated, x))\n"
    ),
    "a session for a method of an object whose class is not known": (
        "from sqlalchemy.orm import Session\nclass Row:\n    def store(self, session: Session):\n"
        f"        session.flush()\nrows = [Row(), Row()]\n{OWN}        for row in rows:\n            row.store(db)\n"
    ),
    "a session for the constructor of a library": (
        f"from vendor import Report\nclass Sales(Report): ...\n{OWN}        Sales(db).run()\n"
    ),
    "a method of a library on an object with the session": (
        "from sqlalchemy.orm import Session\nfrom vendor import Report\nclass Own(Report):\n"
        "    def __init__(self, session: Session):\n        self.session = session\n"
        f"{OWN}        Own(db).run()\n"
    ),
    "an object of a project whose session has no class": (
        "class Notes:\n    def __init__(self):\n        self.session = None\n    def store(self):\n"
        f"        self.session.flush()\n{OWN}        own = Notes()\n        own.session = db\n        own.store()\n"
    ),
    "a session stored in an object of a library": (
        f"from vendor import Report\n{OWN}        own = Report()\n        own.session = db\n        own.run()\n"
    ),
    "a signature that is called": f"{OWN}        u.s(x)()\n@queue.task\ndef u(x):\n{OWN.partition(':\n')[2]}",
    "settings that a function changes": (
        "def archive():\n    settings = make_settings()\n    settings.url = 'archive'\n    return settings\n"
        f"{OWN.replace('make_settings()', 'archive()')}"
    ),
    "settings that the module changes": (
        f"settings = make_settings()\nsettings.use('archive')\n{OWN.replace('make_settings()', 'settings')}"
    ),
    "settings that the task changes": OWN.replace(
        ENGINE, "own = make_settings()\n    own.use('archive')\n    engine = create_engine(own)"
    ),
    "settings that the task makes again": OWN.replace(
        ENGINE, "own = make_settings()\n    own = type(own)('archive')\n    engine = create_engine(own)"
    ),
}


@pytest.mark.parametrize("name", LEAVES)
def test_a_task_that_a_split_would_change(tmp_path: Path, name: str) -> None:
    """It does what it did, because it is left as it is."""
    files = SUPPORT | {"src/app/tasks.py": f"{HEADER}{LEAVES[name]}"}
    write_files(tmp_path / "old", files)
    convert_files(tmp_path / "new", files)
    before = outcome(tmp_path / "old", Stage(is_new=False), [1, 2])
    assert outcome(tmp_path / "new", Stage(is_new=True), [1, 2]) == before


NOTES = "    def store(self, n):\n        self.session.delete(n)\n"
INIT = "    def __init__(self, session: Session):\n        self.session = session\n"
FIELDS = "from dataclasses import dataclass, field\n@dataclass\nclass Notes:\n"
OBJECTS = {
    "a dataclass": (
        f"{FIELDS}    session: Session\n{NOTES}",
        "Notes(db).store(1)",
    ),
    "a dataclass with defaults": (
        f"{FIELDS}    session: Session | None = None\n    names: list[str] = field(default_factory=list)\n{NOTES}",
        "notes = Notes(session=db)\n        notes.store(1)\n        notes.names.append('a')\n        log(notes.names)",
    ),
    "a class that declares its session": (
        f"class Notes:\n    session: Session\n{INIT}{NOTES}",
        "Notes(db).store(1)",
    ),
    "a method of a class beside a library": (
        f"from vendor import Report\nclass Base:\n{INIT}{NOTES}class Notes(Base, Report): ...\n",
        "Notes(db).store(1)",
    ),
    "an object that gets the session later": (
        f"class Notes:\n    session: Session\n{NOTES}",
        "notes = Notes()\n        notes.session = db\n        notes.store(1)",
    ),
}


@pytest.mark.parametrize("name", OBJECTS)
def test_an_object_with_the_session(tmp_path: Path, name: str) -> None:
    """The task is split, and awaits the methods of its objects."""
    source, use = OBJECTS[name]
    files = SUPPORT | {TASKS: f"{HEADER}from sqlalchemy.orm import Session\n{source}{OWN}        {use}\n"}
    write_files(tmp_path / "old", files)
    converted = convert_files(tmp_path / "new", files)
    assert (converted.codes, "return runner.run(_t_body, x)" in converted.files[TASKS]) == ([], True)
    before = outcome(tmp_path / "old", Stage(is_new=False), [1, 2])
    assert outcome(tmp_path / "new", Stage(is_new=True), [1, 2]) == before


@pytest.mark.parametrize(("place", "is_left"), [("before the scope", True), ("in the scope", False)])
def test_settings_that_a_cache_keeps(tmp_path: Path, place: str, *, is_left: bool) -> None:
    """The runner has the same ones, and makes its engine where the scope is entered, not where the task made it."""
    source = OWN.replace(ENGINE, "own = make_settings()\n    engine = create_engine(own)")
    line = "        own.use('archive')\n"
    source = source.replace("    with ", f"{line[4:]}    with ") if place == "before the scope" else source + line
    config = "from functools import cache\n" + SUPPORT[CONFIG].replace("def make", "@cache\ndef make")
    files = SUPPORT | {CONFIG: config, TASKS: HEADER + source}
    write_files(tmp_path / "old", files)
    converted = convert_files(tmp_path / "new", files)
    assert ("CV042" in converted.codes) == is_left
    before = outcome(tmp_path / "old", Stage(is_new=False), [1, 2])
    assert outcome(tmp_path / "new", Stage(is_new=True), [1, 2]) == before


# -- a project that is converted again, after a change by hand -------------------------------------------------


BOOKS = (
    "from sqlalchemy.orm import Session\ndef add(session: Session, n=0):\n    session.flush()\n    session.delete(n)\n"
)
ADDS = f"from app.books import add\n{OWN}        add(db, x)\n"
ROUTE = (
    "from fastapi import APIRouter\nfrom kwik.dependencies import Session\nfrom app.books import add\n"
    "router = APIRouter()\n@router.get('/')\ndef route(session: Session):\n    add(session)\n"
)
"""It uses the function that the task uses as well, so the first conversion makes this one a coroutine function."""
AGAIN = {
    "a runner is made": (
        {TASKS: ADDS, JOBS: "", "pyproject.toml": ""},
        {JOBS: ("", SUPPORT[JOBS]), "pyproject.toml": ("", SUPPORT["pyproject.toml"])},
    ),
    "a runner is made for a task with a function in it": (
        {
            TASKS: (
                f"from app.books import add\n{OWN}        def go(n):\n            add(db, n)\n            return n\n"
                "        def all_of(names):\n            return [go(name) for name in names]\n        log(all_of(x))\n"
            ),
            JOBS: "",
            "pyproject.toml": "",
        },
        {JOBS: ("", SUPPORT[JOBS]), "pyproject.toml": ("", SUPPORT["pyproject.toml"])},
    ),
    "a runner is written so that it can be read": (
        {TASKS: ADDS, JOBS: SUPPORT[JOBS].replace("(make_settings)", "(lambda: make_settings(*()))")},
        {JOBS: ("lambda: make_settings(*())", "make_settings")},
    ),
    "a runner gets the variable of the tasks": (
        {
            CONFIG: f"{SUPPORT[CONFIG]}settings = make_settings()\nsettings.use('archive')\n",
            TASKS: f"from app.config import settings\n{ADDS.replace('make_settings()', 'settings')}",
        },
        {JOBS: ("import make_settings", "import settings", "(make_settings)", "(lambda: settings)")},
    ),
    "a call with arguments is put into a function": (
        {
            CONFIG: f"{SUPPORT[CONFIG]}URL = 'archive'\n",
            JOBS: SUPPORT[JOBS]
            .replace("import make_settings", "import *")
            .replace("make_settings", "lambda: Settings(URL)"),
            TASKS: f"from app.config import *\n{ADDS.replace('make_settings()', 'Settings(URL)')}",
        },
        {
            CONFIG: ("URL = 'archive'\n", "URL = 'archive'\ndef archive():\n    return Settings(URL)\n"),
            JOBS: ("lambda: Settings(URL)", "archive"),
            TASKS: ("Settings(URL)", "archive()"),
        },
    ),
    "the settings of a task are written in the call": (
        {TASKS: ADDS.replace(ENGINE, "own = make_settings()\n    log(own)\n    engine = create_engine(own)")},
        {TASKS: ("create_engine(own)", "create_engine(make_settings())")},
    ),
    "a function is called by its name": (
        {TASKS: f"{ADDS}        list(map(db.delete, x))\n"},
        {TASKS: ("list(map(db.delete, x))", "[db.delete(n) for n in x]")},
    ),
    "a thread gets data": (
        {TASKS: f"{IN_THREAD}{ADDS}        ThreadPoolExecutor().submit(lambda: add(db, len(x))).result()\n"},
        {
            TASKS: (
                "ThreadPoolExecutor().submit(lambda: add(db, len(x))).result()",
                "add(db, ThreadPoolExecutor().submit(len, x).result())",
            )
        },
    ),
}
"""For each advice to convert again: the files, and what is replaced in the converted ones, as pairs of old and new."""


@pytest.mark.parametrize("is_shared", [False, True])
@pytest.mark.parametrize("name", AGAIN)
def test_a_task_that_is_split_by_a_second_conversion(tmp_path: Path, name: str, *, is_shared: bool) -> None:
    """The advice is carried out on what the first conversion gave, and the task does what it did at the start."""
    given, changes = AGAIN[name]
    files = SUPPORT | {"src/app/books.py": BOOKS} | given
    files[TASKS] = HEADER + files[TASKS]
    if is_shared:
        files["src/app/api.py"] = ROUTE
    write_files(tmp_path / "old", files)
    first = convert_files(tmp_path / "new", files)
    assert "_t_body" not in first.files[TASKS]
    assert ("async def add(" in first.files["src/app/books.py"]) == is_shared
    changed = files | first.files
    for path, texts in changes.items():
        for old, new in zip(texts[::2], texts[1::2], strict=True):
            assert changed[path].count(old) == 1
            changed[path] = changed[path].replace(old, new)
    second = convert_files(tmp_path / "new", changed)
    assert (second.codes, "return runner.run(_t_body, x)" in second.files[TASKS]) == ([], True)
    before = outcome(tmp_path / "old", Stage(is_new=False), [1, 2])
    assert outcome(tmp_path / "new", Stage(is_new=True), [1, 2]) == before


AGAINST = (
    "def again(function, *args):\n    try:\n        return function(*args)\n    except KeyError:\n"
    "        return function(*args)\n"
)
PASSED_ON = {
    "to a function that calls it": (AGAINST, "again(add, db, x)"),
    "after another argument": (
        "def timed(label, function, *args):\n    log(label)\n    return function(*args)\n",
        "timed('add', add, db, x)",
    ),
    "to a function that calls it for each item": (
        "def each(items, function):\n    for item in items:\n        function(item)\n",
        "each(x, send)",
    ),
    "in a loop over functions": ("", "for step in (send,):\n            step(x)"),
    "in a table of the task": ("", "steps = {'a': send}\n        steps['a'](x)"),
    "in a function of the task": (AGAINST, "def go():\n            again(add, db, x)\n        go()"),
    "to a library": ("", "log(send)"),
}
SENDS = (
    f"{HEADER.partition('queue')[0]}{BOOKS}"
    "def send(n):\n    with create_session(create_engine(make_settings())) as own:\n        own.flush()\n"
)


def _said(entries: Iterable[Entry]) -> list[tuple[str, str]]:
    """
    Return the code and the text of the entries, without what differs once a first conversion was made.

    That moves the lines, and what becomes a coroutine is one by then.
    """
    return [(entry.code, re.sub(r"\d+", "", entry.message).replace("becomes a", "is a")) for entry in entries]


@pytest.mark.parametrize("root", ["add(session)\n    send(1)", "get(session)"])
@pytest.mark.parametrize("name", PASSED_ON)
def test_a_function_that_a_split_task_passes_on(tmp_path: Path, name: str, root: str) -> None:
    """
    It has an entry when nothing awaits it, also when an earlier conversion has made it a coroutine function.

    The same goes for one that a route depends on: in a task, this is no registration.
    """
    source, use = PASSED_ON[name]
    route = ROUTE.replace("import add\n", "import add, send\n").replace("add(session)", root)
    if root == "get(session)":
        route = route.replace("(session: Session)", "(one=Depends(add), two=Depends(send))").replace(root, "return one")
        route = route.replace("import APIRouter", "import APIRouter, Depends")
    files = SUPPORT | {
        "src/app/books.py": SENDS,
        "src/app/api.py": route,
        TASKS: f"{HEADER}from app.books import add, send\n{source}{OWN}        {use}\n",
    }
    once = convert_files(tmp_path / "once", files)
    [entry] = once.entries
    assert (entry.code in {"CV011", "CV022"}, "_t_body" in once.files[TASKS]) == (True, True), entry
    first = convert_files(tmp_path / "twice", files | {JOBS: "", "pyproject.toml": ""})
    assert first.codes == ["CV043"]
    second = convert_files(tmp_path / "twice", files | first.files | {JOBS: SUPPORT[JOBS]})
    assert _said(second.entries) == _said(once.entries)
    assert second.files[TASKS] == once.files[TASKS]


@pytest.mark.parametrize("is_shared", [False, True])
def test_a_function_that_is_called_by_its_name(tmp_path: Path, *, is_shared: bool) -> None:
    """A task that gives one away with its session is left as it is, and split once it does what the entry asks for."""
    passed, called = (
        "again(add, db, x)",
        "try:\n            add(db, x)\n        except KeyError:\n            add(db, x)",
    )
    source = f"{HEADER}from app.books import add\n{AGAINST}{OWN}        {passed}\n"
    files = SUPPORT | {"src/app/books.py": BOOKS, TASKS: source}
    write_files(tmp_path / "old", files)
    before = outcome(tmp_path / "old", Stage(is_new=False), [1, 2])
    entry = next(entry for entry in convert_files(tmp_path / "new", files).entries if entry.path.name == "tasks.py")
    assert (entry.code, "call the function by its name in the task" in str(entry.fix)) == ("CV042", True)
    assert outcome(tmp_path / "new", Stage(is_new=True), [1, 2]) == before
    files |= {TASKS: source.replace(passed, called)} | ({"src/app/api.py": ROUTE} if is_shared else {})
    second = convert_files(tmp_path / "new", files)
    assert (second.codes, "return runner.run(_t_body, x)" in second.files[TASKS]) == ([], True)
    assert outcome(tmp_path / "new", Stage(is_new=True), [1, 2]) == before


def test_a_function_that_awaits_what_the_task_passes_on(tmp_path: Path) -> None:
    """It is what the entry asks for: once it is done, there is no entry, and the task does what it did."""
    files = SUPPORT | {
        "src/app/books.py": BOOKS,
        "src/app/api.py": ROUTE,
        TASKS: f"{HEADER}from app.books import add\n{AGAINST}{OWN}        again(add, db, x)\n",
    }
    write_files(tmp_path / "old", files)
    first = convert_files(tmp_path / "new", files | {JOBS: "", "pyproject.toml": ""})
    source = first.files[TASKS].replace("def again", "async def again").replace("return f", "return await f")
    second = convert_files(tmp_path / "new", files | first.files | {JOBS: SUPPORT[JOBS], TASKS: source})
    assert (second.codes, "await again(add, db, x)" in second.files[TASKS]) == ([], True)
    before = outcome(tmp_path / "old", Stage(is_new=False), [1, 2])
    assert outcome(tmp_path / "new", Stage(is_new=True), [1, 2]) == before


REPO = (
    "from app.books import add\nfrom sqlalchemy.orm import Session\nclass Repo:\n"
    "    def __init__(self, session: Session):\n        self.session = session\n"
    "    def store(self, n):\n        add(self.session, n)\n"
)


def test_a_task_and_what_a_later_conversion_no_longer_awaits(tmp_path: Path) -> None:
    """
    A method that only the task uses calls what a route has made a coroutine function, which the first run leaves.

    When the task is split after its entry is carried out, the report of unresolved calls says so. Corrected before, the
    task does what it did; corrected afterwards, the call in the body of the task has an entry of its own.
    """
    store = "list(map(repo.store, x))"
    files = SUPPORT | {
        "src/app/books.py": BOOKS,
        "src/app/api.py": ROUTE,
        "src/app/repo.py": REPO,
        TASKS: f"{HEADER}from app.repo import Repo\n{OWN}        repo = Repo(db)\n        {store}\n",
    }
    write_files(tmp_path / "old", files)
    first = convert_files(tmp_path / "first", files)
    # ``map`` calls ``store`` without awaiting it, so that stays sync as well.
    assert (first.codes, "async def add" in first.files["src/app/books.py"]) == (["CV030", "CV042"], True)
    files |= first.files | {TASKS: first.files[TASKS].replace(store, "[repo.store(n) for n in x]")}
    split = convert_files(tmp_path / "split", files)
    assert "async def _t_body" in split.files[TASKS]
    [entry] = split.entries
    assert (entry.code, entry.path.name, entry.message.partition("` in ")[0]) == ("CV010", "repo.py", "`add")

    def corrected(source: str) -> str:
        return source.replace("def store", "async def store").replace("        add(", "        await add(")

    repo = {"src/app/repo.py": corrected(files["src/app/repo.py"])}
    before = convert_files(tmp_path / "new", files | repo)
    assert (before.codes, "[await repo.store(n) for n in x]" in before.files[TASKS]) == ([], True)
    done = outcome(tmp_path / "old", Stage(is_new=False), [1, 2])
    assert outcome(tmp_path / "new", Stage(is_new=True), [1, 2]) == done
    [entry] = convert_files(tmp_path / "late", files | split.files | repo).entries
    assert (entry.code, entry.path.name, entry.message.partition("` in ")[0]) == ("CV010", "tasks.py", "`repo.store")


GIVEN = (
    "def put(session: Session, n):\n    session.delete(n)\nclass Keep:\n    def __init__(self, session: Session):\n"
    "        self.session = session\n    def put(self, n):\n        self.session.delete(n)\n"
)
STEP = "class Step:\n    def __init__(self, run):\n        self.run = run\n"
GETS_BOTH = {
    "a function": ("def load(session: Session, keep):\n    add(session)\n    keep(session, 1)\n", "load(db, put)"),
    "a function under another name": (
        "def load(session: Session, keep):\n    add(session)\n    other = keep\n    other(session, 1)\n",
        "load(db, put)",
    ),
    "a function that one of its own calls": (
        "def load(session: Session, keep):\n    add(session)\n    def one():\n        keep(session, 1)\n    one()\n",
        "load(db, put)",
    ),
    "a function that it passes on": (
        (
            "def inner(session: Session, keep):\n    add(session)\n    keep(session, 1)\n"
            "def load(session: Session, function):\n    inner(session, function)\n"
        ),
        "load(db, put)",
    ),
    "a list": (
        "def load(session: Session, steps):\n    add(session)\n    for step in steps:\n        step(session, 1)\n",
        "load(db, [put])",
    ),
    "a function that something else calls": (
        "def load(session: Session, keep):\n    add(session)\n    list(map(keep, [session], [1]))\n",
        "load(db, put)",
    ),
    "a list that it passes on": (
        (
            "def inner(session: Session, steps):\n    add(session)\n    for step in steps:\n        step(session, 1)\n"
            "def load(session: Session, steps):\n    inner(session, steps)\n"
        ),
        "load(db, [put])",
    ),
    "a dictionary": (
        "def load(session: Session, steps):\n    add(session)\n    steps['a'](session, 1)\n",
        "load(db, {'a': put})",
    ),
    "a lambda": (
        "def load(session: Session, keep):\n    add(session)\n    keep(session)\n",
        "load(db, lambda own: own.delete(1))",
    ),
    "a class": ("def load(session: Session, cls):\n    add(session)\n    cls(session).put(1)\n", "load(db, Keep)"),
    "an object with the function": (
        (
            "class Step:\n    def __init__(self, function):\n        self.function = function\n"
            "    def run(self, session: Session):\n        add(session)\n        self.function(session, 1)\n"
        ),
        "Step(put).run(db)",
    ),
    "an object that has the function": (
        f"{STEP}def load(session: Session, step):\n    add(session)\n    step.run(session, 1)\n",
        "load(db, Step(put))",
    ),
    "a list of such objects": (
        (
            f"{STEP}def load(session: Session, steps):\n    add(session)\n    for one in steps:\n"
            "        one.run(session, 1)\n"
        ),
        "load(db, [Step(put)])",
    ),
}


@pytest.mark.parametrize("name", GETS_BOTH)
def test_a_coroutine_function_that_an_earlier_run_made(tmp_path: Path, name: str) -> None:
    """
    What gets the session and a function is ``async def`` after a first run, and does not await the function.

    So the task is left with the same entry in each run, also when nothing has changed in between.
    """
    source, use = GETS_BOTH[name]
    imports = "from sqlalchemy.orm import Session\nfrom app.books import add\n"
    tasks = f"{HEADER}{imports}{GIVEN}{source}{OWN}        {use}\n"
    files = SUPPORT | {"src/app/books.py": BOOKS, "src/app/api.py": ROUTE, TASKS: tasks}
    [once] = [entry for entry in convert_files(tmp_path / "once", files).entries if entry.code != "CV021"]
    assert once.code == "CV042"
    first = convert_files(tmp_path / "twice", files | {JOBS: "", "pyproject.toml": ""})
    assert "async def " in first.files[TASKS]
    second = convert_files(tmp_path / "twice", files | first.files | {JOBS: SUPPORT[JOBS]})
    assert _said(entry for entry in second.entries if entry.code != "CV021") == _said([once])


BOX = (
    "class Box:\n    def __init__(self, function, session):\n        self.function, self.session = function, session\n"
    "    def go(self):\n        self.function(self.session, 1)\n"
)


NAMING = {
    "nothing else": ("add(session)", ""),
    "a call and a name": ("add(session)", "    log(add)\n"),
    "a call and a dependency": ("add(session)", "@router.get('/2')\ndef other(n=Depends(add)):\n    ...\n"),
    "a dependency": ("...", "@router.get('/2')\ndef other(n=Depends(add)):\n    ...\n"),
}
"""What else the application does with the function: in a route, and after it."""


@pytest.mark.parametrize("name", NAMING)
def test_a_function_that_a_task_gives_away_with_its_session(tmp_path: Path, name: str) -> None:
    """
    Nothing shows what the object does with both, so the task is left, in each run, whoever else names the function.

    Its other entries only ask to look at it, and are not there again once it is a coroutine function.
    """
    called, after = NAMING[name]
    imports = "import add\nfrom fastapi import Depends\nfrom vendor import log\n"
    files = SUPPORT | {
        "src/app/books.py": BOOKS,
        "src/app/api.py": ROUTE.replace("import add\n", imports).replace("add(session)", called) + after,
        TASKS: f"{HEADER}from app.books import add\n{BOX}{OWN}        Box(add, db).go()\n",
    }
    first = convert_files(tmp_path / "first", files)
    assert "async def add(" in first.files["src/app/books.py"]
    assert [entry.code for entry in first.entries if entry.path.name == "tasks.py"] == ["CV042"]
    assert convert_files(tmp_path / "again", files | first.files).codes == ["CV042"]


ASKING = {
    "for a coroutine function": (
        (
            "async def load(session: Session, keep):\n    if inspect.iscoroutinefunction(keep):\n"
            "        await keep(session, 1)\n    else:\n        keep(session, 1)\n"
        ),
        "load(db, put)",
    ),
    "for something to await": (
        (
            "async def load(session: Session, keep):\n    found = keep(session, 1)\n"
            "    if inspect.isawaitable(found):\n        found = await found\n    return found\n"
        ),
        "load(db, put)",
    ),
    "for something to await, of a list": (
        (
            "async def load(session: Session, steps):\n    for step in steps:\n        found = step(session, 1)\n"
            "        if inspect.isawaitable(found):\n            await found\n"
        ),
        "load(db, [put])",
    ),
    "for something to await, of a class": (
        (
            "async def load(session: Session, cls):\n    found = cls(session).put(1)\n"
            "    if inspect.isawaitable(found):\n        await found\n"
        ),
        "load(db, Keep)",
    ),
}


@pytest.mark.parametrize("name", ASKING)
def test_a_coroutine_function_that_asks(tmp_path: Path, name: str) -> None:
    """
    It awaits a coroutine, and takes what stays sync for a function that is done: nothing fails, and nothing is stored.

    So the task is left, until the function that it passes on is a coroutine function too.
    """
    source, use = ASKING[name]
    tasks = f"{HEADER}import inspect\nfrom sqlalchemy.orm import Session\n{GIVEN}{source}{OWN}        {use}\n"
    left = convert_files(tmp_path / "left", SUPPORT | {TASKS: tasks})
    assert [entry.code for entry in left.entries if entry.code != "CV021"] == ["CV042"]
    tasks = tasks.replace("def put", "async def put").replace(" session.delete", " await session.delete")
    tasks = tasks.replace("self.session.delete", "await self.session.delete")
    assert convert_files(tmp_path / "split", SUPPORT | {TASKS: tasks}).codes == []


@pytest.mark.parametrize(
    ("name", "call"),
    [
        ("a function", "keep(session, 1)"),
        ("a list that it passes on", "step(session, 1)"),
        ("an object with the function", "self.function(session, 1)"),
    ],
)
def test_a_coroutine_function_that_is_corrected(tmp_path: Path, name: str, call: str) -> None:
    """Once it awaits the function, and this one is a coroutine function too, the task is split and does what it did."""
    source, use = GETS_BOTH[name]
    imports = "from sqlalchemy.orm import Session\nfrom app.books import add\n"
    tasks = f"{HEADER}{imports}{GIVEN}{source}{OWN}        {use}\n"
    files = SUPPORT | {"src/app/books.py": BOOKS, "src/app/api.py": ROUTE, TASKS: tasks}
    write_files(tmp_path / "old", files)
    changed = convert_files(tmp_path / "new", files).files
    for old, new in (
        (f"  {call}", f"  await {call}"),
        ("\ndef put(session: Session, n):\n    session", "\nasync def put(session, n):\n    await session"),
    ):
        assert changed[TASKS].count(old) == 1
        changed[TASKS] = changed[TASKS].replace(old, new)
    second = convert_files(tmp_path / "new", files | changed)
    assert (set(second.codes) <= {"CV021"}, "return runner.run(_t_body, x)" in second.files[TASKS]) == (True, True)
    before = outcome(tmp_path / "old", Stage(is_new=False), [1, 2])
    assert outcome(tmp_path / "new", Stage(is_new=True), [1, 2]) == before


RESULTS = (
    "store(db, 1)",
    "return store(db, 1)",
    "return [store(db, n) for n in x]",
    "return [Rows(db).store(n) for n in x]",
    "return {'total': store(db, 1)}",
    "return {n: store(db, n) for n in x}",
    "return {'all': [store(db, n) for n in x], 'one': store(db, 3)}",
    "ids = [store(db, n) for n in x]\nreturn ids",
    "ids = [store(db, n) for n in x]\nreturn ids, Rows(db).store(3)",
    "ids = []\nfor n in x:\n    ids.append(store(db, n))\nreturn ids",
    "found = {}\nfor n in x:\n    found[n] = store(db, n)\nreturn found",
    "found = []\ndef go(n):\n    found.append(store(db, n))\nfor n in x:\n    go(n)\nreturn found",
    "def go(n):\n    return [store(db, n)]\nreturn [go(n) for n in x]",
    "total = store(db, 1)\nlog('then')\nreturn total",
    "total = store(db, 1)\nreturn total, 'x'",
    "return store(db, 1) if x else store(db, 2)",
    "return store(db, 1) + store(db, 2)",
    "return f'{store(db, 1)} rows'",
    "return len([store(db, n) for n in x])",
    "return sorted([store(db, n) for n in x], reverse=True)",
    "return list([store(db, n) for n in x])",
    "return sum([store(db, n) for n in x])",
    "return max(store(db, 1), 0)",
    "if store(db, 1):\n    log('yes')",
    "first, *rest = [store(db, n) for n in [1, 2]]\nreturn first",
    "return store(db, store(db, 1) + 1)",
)
"""What a task may do with what a function gives that has a session."""


@pytest.mark.parametrize("use", RESULTS)
def test_the_results_of_a_task_that_is_converted_twice(tmp_path: Path, use: str) -> None:
    """The task awaits each call where it needs the result, also in what it returns, as in one conversion."""
    books = (
        "from sqlalchemy.orm import Session\ndef store(session: Session, n):\n    session.flush()\n"
        "    session.delete(n)\n    return n\nclass Rows:\n    def __init__(self, session: Session):\n"
        "        self.session = session\n    def store(self, n):\n        return store(self.session, n)\n"
    )
    route = ROUTE.replace("import add", "import Rows, store").replace("add(session)", "Rows(session).store(1)")
    tasks = f"{HEADER}from app.books import Rows, store\n{OWN}{indent(use, ' ' * 8)}\n"
    files = SUPPORT | {"src/app/books.py": books, "src/app/api.py": route, TASKS: tasks}
    write_files(tmp_path / "old", files)
    once = convert_files(tmp_path / "once", files)
    first = convert_files(tmp_path / "twice", files | {JOBS: "", "pyproject.toml": ""})
    second = convert_files(tmp_path / "twice", files | first.files | {JOBS: SUPPORT[JOBS]})
    assert (second.codes, second.files[TASKS]) == ([], once.files[TASKS])
    before = outcome(tmp_path / "old", Stage(is_new=False), [1, 2])
    assert outcome(tmp_path / "twice", Stage(is_new=True), [1, 2]) == before


def test_the_arguments_of_a_split_task(tmp_path: Path) -> None:
    """The body gets each one under the name that it has in the task."""
    source = (
        f"@queue.task\ndef t(a, /, b=1, *args, c, d=2, **kwargs):\n    {ENGINE}\n    s = create_session(engine)\n"
        "    with session_scope(session=s):\n        s.flush()\n    return a, b, args, c, d, kwargs\n"
    )
    convert_files(tmp_path, SUPPORT | {"src/app/tasks.py": HEADER + source})
    result, *_ = outcome(tmp_path, Stage(is_new=True), 1, 2, 3, 4, c=5, e=6)
    assert result == (1, 2, (3, 4), 5, 2, {"e": 6})
    result, *_ = outcome(tmp_path, Stage(is_new=True), 1, c=2, d=3)
    assert result == (1, 1, (), 2, 3, {})


@pytest.mark.parametrize("first", ["app", "app.jobs", "app.tasks"])
@pytest.mark.parametrize("name", [*CIRCLES, *NO_CIRCLES])
def test_the_imports_of_the_runner_work(tmp_path: Path, name: str, first: str) -> None:
    """Whichever module is imported first."""
    source, _ = SHAPES["the same name twice"]
    more = {f"src/app/{path}.py": text for path, text in with_runner((CIRCLES | NO_CIRCLES)[name]).items()}
    convert_files(tmp_path, SUPPORT | {"src/app/tasks.py": f"{HEADER}@queue.task\ndef t(x):\n{source}"} | more)
    stage = Stage(is_new=True)
    with on(stage, tmp_path):
        importlib.import_module(first)
        importlib.import_module("app.tasks").t(1)
    assert stage.done == ["begin", "flush", "commit", "end"]


# -- tasks in random projects ----------------------------------------------------------------------------------


SEEDS = 12
RUNNER = "from kwik.runner import AsyncRunner\n\ndef settings():\n    return 1\n\nrunner = AsyncRunner(settings)\n"
FORMS = (
    ("made = create_session(own)\nwith session_scope(session=made, commit=True) as session:\n{}", False),
    ("with session_scope(session=create_session(own)) as session:\n{}", False),
    ("made = create_session(own)\nwith session_scope(session=made) as session:\n{}", True),
)
"""What comes after the engine, and whether it is in a ``try`` that closes it."""
CLOSES = (
    "finally:\n    own.dispose()\n",
    "finally: own.dispose()\n",
    "except KeyError:\n    session.rollback()\n    raise\nfinally:\n    made.close()\n    own.dispose()\n",
)
"""The end of such a ``try``."""
CALLED = "def inner():\n{}return inner()\n"
"""What the scope has in some tasks: a function of the task, which does all of it and is called by its name."""
SHARED = ("engine", "archive", "new_session", "work()", "raw_session", "Holder", "asyncio.run")
"""What a statement has that uses an engine of a module, or starts an event loop."""


def _tasks(seed: int, files: dict[str, str]) -> str:
    """Return a module with tasks, which do what the functions of a random project do; most use no shared engine."""
    writer = projects._Writer(seed)
    writer.rng.seed(-seed - 1)
    source = f"{RUNNER}queue = Celery('x')\n"
    own = tuple(one for one in projects.STATEMENTS if not any(name in one for name in SHARED))
    for number, statements in enumerate((projects.STATEMENTS, own, own, own)):
        with patch.object(projects, "STATEMENTS", statements):
            _, _, body = writer.function("body").partition("\n")
        form, is_closed = writer.rng.choice(FORMS)
        code = form.format(indent(CALLED.format(body), "    ") if writer.happens(0.3) else body)
        if is_closed:
            code = f"try:\n{indent(code, '    ')}{writer.rng.choice(CLOSES)}"
        source += f"@queue.task\ndef task{number}():\n    own = create_engine(settings())\n{indent(code, '    ')}"
    known = {name.removeprefix("src/app/").removesuffix(".py"): f"\n{text}" for name, text in files.items()}
    imports = "".join(
        f"from app.{module} import {target}\n"
        for target in (*writer.functions, *projects.NAMES)
        for module, text in known.items()
        if any(f"{start}{target}{end}" in text for start, end in projects.DEFINITIONS)
    )
    return projects._styled(f"from app.engines import engine, archive\n{imports}{source}", writer.rng)


@pytest.mark.parametrize("seed", range(SEEDS))
def test_tasks_of_a_random_project(tmp_path: Path, monkeypatch: pytest.MonkeyPatch, seed: int) -> None:
    """Each task that is split does what it did, and the second conversion changes nothing."""
    check_random_project(tmp_path, monkeypatch, seed)


def check_random_project(tmp_path: Path, monkeypatch: pytest.MonkeyPatch, seed: int) -> dict[str, Task]:
    """Do what the test of the random projects does with one that has tasks as well, and return these."""
    files = projects.random_project(seed)
    files["src/app/tasks.py"] = _tasks(seed, files)
    files["pyproject.toml"] += 'runner = "app.tasks:runner"\n'
    contents, run, found = projects.modules, projects.run, {}
    stage = Stage(is_new=True)

    class RandomRunner(Runner):
        """A runner whose sessions are those of the random projects."""

        def __init__(self, _: object) -> None:
            self.stage = stage

        def transaction(self, *, commit: bool = True) -> object:
            assert stage.is_running
            return projects._AsyncScope(projects.AsyncSession(projects.AsyncEngine()), commit=commit)

    def modules(**given: bool) -> dict[str, ModuleType]:
        runner = ModuleType("kwik.runner")
        runner.AsyncRunner = RandomRunner
        return contents(**given) | {"kwik.runner": runner}

    def run_all(analysis: Analysis) -> None:
        run(analysis)
        found.update(analysis.tasks)

    for cls in (projects.Engine, projects.Neutral):
        monkeypatch.setattr(cls, "dispose", lambda _: None, raising=False)
    monkeypatch.setattr(projects.SyncSession, "close", lambda _: None)  # which the runner does unasked
    monkeypatch.setattr(projects, "MODULES", (*projects.MODULES, "tasks"))
    monkeypatch.setattr(projects, "random_project", lambda _: files)
    monkeypatch.setattr(projects, "modules", modules)
    monkeypatch.setattr(projects, "run", run_all)
    projects.test_a_random_project(tmp_path, seed)
    return found
