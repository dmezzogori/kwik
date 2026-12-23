"""Tests for functions out of a module that the code loads itself, and that get an async session or connection."""

from pathlib import Path

import pytest

from .snippets import Project, convert_files

LOADING = """import importlib, importlib.util, runpy
from collections.abc import Callable, Iterator
from functools import cache
from importlib import import_module
from importlib.machinery import SourceFileLoader
from types import ModuleType
from typing import Any
import pytest
from sqlalchemy.orm import Session
from vendor import audit, make_step

def load():
    spec = importlib.util.spec_from_file_location("revision_7", "alembic/versions/7_fill.py")
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module
"""
REASON = "it is from a module that the code loads itself, and it gets an async session or connection"
FIX = (
    "when it stays sync, give it the sync one, as with `{}`; when it is `async def`, as after a conversion, await the "
    "call"
)


def converted_test(tmp_path: Path, *lines: str, before: str = "", parameters: str = "") -> Project:
    """Convert a test with a session, whose body has these lines, and what is ``before`` it in the module."""
    body = "".join(f"    {line}\n" for line in lines)
    source = f"{LOADING}{before}def test_it(session: Session{parameters}):\n{body}"
    return convert_files(tmp_path, {"tests/test_it.py": source, "src/app/m.py": ""})


@pytest.mark.parametrize(
    ("before", "call", "fix"),
    [
        ("FILL = load().fill\n", "FILL(session.connection())", "await (await session.connection()).run_sync(FILL)"),
        (
            "def find():\n    return load().fill\nFILL = find()\n",
            "FILL(session.connection(), 3)",
            "await (await session.connection()).run_sync(FILL, ...)",
        ),
        ("REVISION = load()\n", "REVISION.fill(session)", "await session.run_sync(REVISION.fill)"),
        ("", "load().fill(session)", "await session.run_sync(load().fill)"),
        ("", "import_module('data.fill').fill(session)", "await session.run_sync(import_module('data.fill').fill)"),
        ("", "__import__('fill').fill(session)", "await session.run_sync(__import__('fill').fill)"),
        ("FILL = getattr(load(), 'fill')\n", "FILL(session)", "await session.run_sync(FILL)"),
        ("FILL = runpy.run_path('fill.py')['fill']\n", "FILL(session)", "await session.run_sync(FILL)"),
        (
            "MADE = SourceFileLoader('a', 'b').load_module()\n",
            "MADE.fill(session)",
            "await session.run_sync(MADE.fill)",
        ),
        (
            "FILL = load().fill\n",
            "FILL('labels', session.connection())",
            "await (await session.connection()).run_sync(lambda sync: FILL(...))",
        ),
        (
            "FILL = load().fill\n",
            "FILL(connection=session.connection())",
            "await (await session.connection()).run_sync(lambda sync: FILL(...))",
        ),
    ],
)
def test_a_function_of_a_loaded_module(tmp_path: Path, before: str, call: str, fix: str) -> None:
    """The call has an entry, in both runs, that gives it the sync session or connection inside the async one."""
    done = converted_test(tmp_path, call, before=before)
    [entry] = done.entries
    target = call.partition("(session")[0].partition("(connection=")[0].partition("('labels'")[0].rpartition(".")[2]
    assert (entry.code, entry.severity) == ("CV030", "edit")
    assert entry.message == f"`tests.test_it.test_it` uses `{target}`: {REASON}"
    assert entry.fix == FIX.format(fix)


@pytest.mark.parametrize(
    ("before", "parameters"),
    [
        ("@pytest.fixture\ndef revision():\n    return load()\n", ", revision"),
        ("@pytest.fixture(scope='module')\ndef revision():\n    module = load()\n    yield module\n", ", revision"),
        ("@pytest.fixture\ndef revision(name):\n    return import_module(name)\n", ", revision"),
    ],
)
def test_a_module_that_a_fixture_loads(tmp_path: Path, before: str, parameters: str) -> None:
    """A parameter of a test says nothing of the module: its fixture does."""
    lines = ("connection = session.connection()", "revision.fill(connection)")
    [entry] = converted_test(tmp_path, *lines, before=before, parameters=parameters).entries
    assert entry.code == "CV030"
    assert "`await connection.run_sync(revision.fill)`" in (entry.fix or "")


@pytest.mark.parametrize(
    ("before", "line", "parameters"),
    [
        ("def typed() -> ModuleType:\n    return load()\nREVISION = typed()\n", "REVISION.fill(session)", ""),
        ("def typed() -> Any:\n    return load()\nREVISION = typed()\n", "REVISION.fill(session)", ""),
        ("def typed() -> ModuleType | None:\n    return load()\n", "typed().fill(session)", ""),
        ("def typed() -> ModuleType:\n    return load()\nFILL = typed().fill\n", "FILL(session)", ""),
        ("FILL: Callable[..., None] = load().fill\n", "FILL(session)", ""),
        ("NAMES: dict[str, Any] = runpy.run_path('fill.py')\n", "NAMES['fill'](session)", ""),
        ("@pytest.fixture\ndef one() -> Iterator[ModuleType]:\n    yield load()\n", "one.fill(session)", ", one"),
        ("@pytest.fixture\ndef one() -> Iterator[Any]:\n    yield load()\n", "one.fill(session)", ", one: Any"),
        ("", "one.fill(session)", ", one: ModuleType"),
    ],
)
def test_annotations_of_what_loads_it(tmp_path: Path, before: str, line: str, parameters: str) -> None:
    """The class of a module, and what stands for any class, say no more of the function than no annotation."""
    [entry] = converted_test(tmp_path, line, before=before, parameters=parameters).entries
    assert (entry.code, entry.message.partition(": ")[2]) == ("CV030", REASON)


ROOTS = '[tool.kwik-migrate]\nasync_roots = ["app.m", "app.plugins.a"]\n'
OF_PROJECT = {
    "src/app/m.py": "from sqlalchemy import Connection\nfrom sqlalchemy.orm import Session\n"
    "def fill(session: Session, name=None):\n    return session.scalar(1)\n"
    "def label(conn: Connection):\n    return conn.scalar(1)\n"
    "def route(session: Session):\n    return fill(session)\n",
}


@pytest.mark.parametrize(
    ("before", "call"),
    [
        ("", "import_module('app.m').fill(session)"),
        ("MODULE: ModuleType = import_module('app.m')\n", "MODULE.fill(session)"),
        ("def find() -> ModuleType:\n    return import_module('app.m')\n", "find().fill(session)"),
        ("NAME = 'm'\n", "import_module(f'app.{NAME}').fill(session)"),
        ("NAME = 'm'\n", "import_module('app.' + NAME).fill(session)"),
        ("NAME: str = 'app.m'\n", "import_module(NAME).fill(session)"),
        ("def again(name: str) -> Any:\n    return import_module(name)\n", "again('app.m').fill(session)"),
        ("", "import_module('app').m.fill(session)"),
        ("", "getattr(import_module('app.m'), 'fill')(session)"),
        ("fill = import_module('app.m').fill\n", "fill(session)"),
        ("", "__import__('app.m', fromlist=['x']).fill(session)"),
        ("NAME = 'm'\n", "getattr(__import__(f'app.{NAME}', fromlist=['x']), 'fill')(session)"),
    ],
)
def test_a_function_of_the_project_that_is_converted(tmp_path: Path, before: str, call: str) -> None:
    """The name of the module shows that it becomes a coroutine: that has the one entry of the call."""
    source = f"{LOADING}{before}def test_it(session: Session):\n    assert {call}\n"
    [entry] = convert_files(tmp_path, OF_PROJECT | {"tests/test_it.py": source}).entries
    assert (entry.code, entry.severity) == ("CV010", "review")
    assert "may be `app.m.fill`, a coroutine after the conversion" in entry.message
    assert entry.fix == "if it is, make `test_it` an `async def` function, and await the call there"


@pytest.mark.parametrize(
    ("before", "call"),
    [
        ("", "import_module('app.m').label(session.connection())"),  # it stays sync
        ("FILL = import_module('app.m').fill\n", "FILL(session)"),  # what the call has is another name
        ("", "import_module('data.m').fill(session)"),
        ("def again(name):\n    return import_module(name)\n", "again('data.m').fill(session)"),
        ("", "import_module(f'data.{1}').fill(session)"),
        ("", "import_module(str(1)).fill(session)"),
        ("", "load().fill(session)"),
        # What is called has no name there.
        ("def find():\n    return import_module('app.m').fill\n", "find()(session)"),
        (
            "def find(name: str) -> Callable[..., Any]:\n    return import_module(f'app.{name}').fill\n",
            "find('m')(session)",
        ),
        ("MODULE = import_module('app.m')\n", "(MODULE.fill if session else make_step)(session)"),
        ("MODULE = import_module('app.m')\n", "(MODULE.fill or make_step)(session)"),
        ("MODULE = import_module('app.m')\n", "getattr(MODULE, str(1))(session)"),
    ],
)
def test_where_nothing_shows_that_it_is_converted(tmp_path: Path, before: str, call: str) -> None:
    """A function of the project with the same name does not make it one: the entry is true of both."""
    source = f"{LOADING}{before}def test_it(session: Session):\n    assert {call}\n"
    [entry] = convert_files(tmp_path, OF_PROJECT | {"tests/test_it.py": source}).entries
    assert (entry.code, entry.message.partition(": ")[2]) == ("CV030", REASON)


def test_the_code_of_a_request(tmp_path: Path) -> None:
    """A route that runs a plugin has the same entry."""
    source = (
        "import importlib\nfrom sqlalchemy.orm import Session\ndef route(session: Session, name: str):\n"
        "    importlib.import_module(f'plugins.{name}').run(session)\n    session.scalar(1)\n"
    )
    [entry] = convert_files(tmp_path, {"src/app/m.py": source}).entries
    assert (entry.code, entry.line) == ("CV030", 4)


WITH_ENGINE = (
    "from importlib import import_module\nfrom fastapi import APIRouter, Depends\nfrom kwik.database import "
    "create_engine, create_session_factory\nfrom sqlalchemy.orm import Session\nengine = create_engine('x')\n"
    "SessionLocal = create_session_factory(engine)\ndef get_db():\n    with SessionLocal() as session:\n"
    "        yield session\nrouter = APIRouter()\nPLUGIN = import_module('vendor.plugin')\n@router.get('/')\n"
    "def route(session: Session = Depends(get_db)):\n    session.scalar(1)\n"
)
OWN_ENGINE = "a sync engine of its own"
OWN_FACTORY = "a sync session factory of its own"


@pytest.mark.parametrize(
    ("line", "gets", "given"),
    [
        ("PLUGIN.fill(engine)", "engine", OWN_ENGINE),
        ("PLUGIN.fill('labels', bind=engine)", "engine", OWN_ENGINE),
        ("PLUGIN.fill(SessionLocal)", "session factory", OWN_FACTORY),
        (
            "PLUGIN.fill(engine, session)",
            "session or connection and an async engine",
            f"the sync one, as with `await session.run_sync(lambda sync: PLUGIN.fill(...))` and {OWN_ENGINE}",
        ),
    ],
)
def test_an_engine_or_a_factory_that_becomes_async(tmp_path: Path, line: str, gets: str, given: str) -> None:
    """It has no `run_sync`, and what works on a sync one needs one of its own."""
    [entry] = convert_files(tmp_path, {"src/app/m.py": f"{WITH_ENGINE}    {line}\n"}).entries
    assert (entry.code, entry.severity) == ("CV030", "edit")
    assert entry.message == (
        f"`app.m.route` uses `fill`: it is from a module that the code loads itself, and it gets an async {gets}"
    )
    assert entry.fix == (
        f"when it stays sync, give it {given}; when it is `async def`, as after a conversion, await the call"
    )


@pytest.mark.parametrize("parameter", ["engine", "engine: Engine"])
def test_the_engine_of_a_test(tmp_path: Path, parameter: str) -> None:
    """The fixture of kwik gives an async one in 2.0, also to a script that a test loads."""
    source = (
        f"from sqlalchemy import Engine\n{LOADING}FILL = load().fill\ndef test_it({parameter}):\n    FILL(engine)\n"
    )
    [entry] = convert_files(tmp_path, {"tests/test_it.py": source, "src/app/m.py": ""}).entries
    assert (entry.code, OWN_ENGINE in (entry.fix or "")) == ("CV030", True)


def test_a_function_that_finds_the_plugin(tmp_path: Path) -> None:
    """The call of what it gives has the entry, whatever the function of the plugin becomes."""
    source = (
        "from importlib import import_module\nfrom sqlalchemy.orm import Session\ndef find(name):\n"
        "    return import_module(f'app.plugins.{name}').handle\n"
        "def route(session: Session, name: str):\n    return find(name)(session)\n"
    )
    plugin = OF_PROJECT["src/app/m.py"].replace("fill", "handle")
    done = convert_files(tmp_path, {"src/app/m.py": source, "src/app/plugins/a.py": plugin, "pyproject.toml": ROOTS})
    assert "async def handle" in done.files["src/app/plugins/a.py"]
    [entry] = done.entries
    assert (entry.code, entry.severity, entry.line) == ("CV030", "edit", 6)
    assert entry.message == f"`app.m.route` uses `find(name)`: {REASON}"
    assert entry.fix == FIX.format("await session.run_sync(find(name))")


@pytest.mark.parametrize(
    "line",
    [
        "audit(session.connection())",  # a library knows what it takes
        "make_step()(session)",
        "load().fill('labels')",
        "load().Labels(session).fill()",  # an object may keep it for later
        "getattr(load(), 'Labels')(session).fill()",
        "import_module('data.fill').default_class(session).fill()",
    ],
)
def test_calls_that_are_not_of_this_kind(tmp_path: Path, line: str) -> None:
    """Nothing is said of a library, of a class, and of a call without a session."""
    assert [one.code for one in converted_test(tmp_path, line).entries if one.code == "CV030"] == []


@pytest.mark.parametrize(
    "lines",
    [
        ("cls = getattr(load(), str(1))", "cls(session).fill()"),
        ("labels_class = getattr(load(), str(1))", "labels_class(session).fill()"),
        ("labels = load().Labels", "labels(session).fill()"),
    ],
)
def test_a_class_in_a_variable(tmp_path: Path, lines: tuple[str, ...]) -> None:
    """It is one by its own name, or by that of the variable when the source does not have the other."""
    assert converted_test(tmp_path, *lines).entries == []


@pytest.mark.parametrize(
    "lines",
    [
        ("await (await session.connection()).run_sync(load().fill)",),
        ("await session.run_sync(load().fill, 3)",),
        ("await load().fill(session)",),
        ("async with load().filled(session) as found:", "    assert found"),
        ("task = asyncio.create_task(load().fill(session))", "await task"),
        ("await asyncio.gather(load().fill(session), load().clear(session))",),
        ("found = load().fill(session)", "await found"),
        ("await asyncio.wait_for(load().fill(session), 3)",),
        ("async for one in load().rows(session):", "    assert one"),
        ("assert [one async for one in load().rows(session)]",),
        ("rows = load().rows(session)", "async for one in rows:", "    assert one"),
        ("def start():", "    return load().fill(session)", "await start()"),
        # What gets an async engine or factory may keep it.
        ("engine = create_async_engine('x')", "load().set_up(engine)", "load().add(async_sessionmaker(engine))"),
        ("engine = sqlalchemy.create_engine('x')", "load().fill(engine)", "load().fill(sessionmaker(engine))"),
    ],
)
def test_right_code_of_2_0(tmp_path: Path, lines: tuple[str, ...]) -> None:
    """What an entry asks for, and a coroutine that is awaited here or later, has none."""
    body = "".join(f"    {line}\n" for line in lines)
    source = (
        "import asyncio, sqlalchemy\nfrom sqlalchemy.orm import sessionmaker\n"
        "from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker, create_async_engine\n"
        f"{LOADING}"
        f"async def test_it(session: AsyncSession):\n{body}"
    )
    done = convert_files(tmp_path, {"tests/test_it.py": source, "src/app/m.py": ""})
    assert (done.entries, done.files["tests/test_it.py"]) == ([], source)


@pytest.mark.parametrize("name", ["engine: AsyncEngine", "make: async_sessionmaker[AsyncSession]"])
def test_a_plugin_that_gets_an_async_one(tmp_path: Path, name: str) -> None:
    """Code of 2.0 may give it one that comes from its callers."""
    source = (
        "from importlib import import_module\nfrom sqlalchemy.ext.asyncio import AsyncEngine, AsyncSession, "
        f"async_sessionmaker\ndef set_up(app, {name}, plugin: str):\n"
        f"    import_module(plugin).set_up(app, {name.partition(':')[0]})\n"
    )
    done = convert_files(tmp_path, {"src/app/m.py": source})
    assert (done.entries, done.files["src/app/m.py"]) == ([], source)


@pytest.mark.parametrize("parameter", ["one", "one: Any"])
@pytest.mark.parametrize("given", ["engine", "make"])
def test_a_plugin_that_gets_one_from_a_dependency(tmp_path: Path, parameter: str, given: str) -> None:
    """Without its class, what it comes from shows whether it is async already, or only becomes it in this run."""
    source = (
        "from importlib import import_module\nfrom typing import Any\nfrom fastapi import APIRouter, Depends\n"
        "from sqlalchemy.ext.asyncio import async_sessionmaker, create_async_engine\n"
        "engine = create_async_engine('x')\nmake = async_sessionmaker(engine)\nrouter = APIRouter()\n"
        "PLUGIN = import_module('vendor.plugin')\n"
        f"async def get_one():\n    return {given}\n@router.get('/')\n"
        f"async def route({parameter}=Depends(get_one)):\n    PLUGIN.touch(one)\n"
    )
    done = convert_files(tmp_path / "right", {"src/app/m.py": source})
    assert (done.entries, done.files["src/app/m.py"]) == ([], source)
    given = given.replace("make", "SessionLocal")
    own = f"from typing import Any\ndef get_one():\n    return {given}\n@router.get('/one')\n"
    source = f"{WITH_ENGINE}{own}def other({parameter}=Depends(get_one)):\n    PLUGIN.touch(one)\n"
    first = convert_files(tmp_path / "first", {"src/app/m.py": source})
    [edit] = [entry for entry in first.entries if entry.severity == "edit"]
    assert (edit.code, "`app.m.other` uses `touch`" in edit.message) == ("CV030", True)
    assert convert_files(tmp_path / "second", {"src/app/m.py": first.files["src/app/m.py"]}).entries == []


def test_an_async_test_that_gives_a_plugin_the_engine(tmp_path: Path) -> None:
    """Without an annotation, that it is `async def` shows that the fixture of kwik is the one of 2.0."""
    source = f"{LOADING}async def test_it(engine):\n    load().set_up(engine)\n"
    done = convert_files(tmp_path, {"tests/test_it.py": source, "src/app/m.py": ""})
    assert (done.entries, done.files["tests/test_it.py"]) == ([], source)


def test_a_parameter_that_gets_a_connection(tmp_path: Path) -> None:
    """A function that a helper is given, and that gets a connection, has the entry of one that gets a session."""
    before = "def check(session: Session, fill):\n    fill(session.connection())\n"
    [entry] = converted_test(tmp_path, "check(session, make_step())", before=before).entries
    assert entry.code == "CV011"
    assert entry.message == (
        "`tests.test_it.check` gives an async connection to its parameter `fill`, and does not await it"
    )
    assert entry.fix == (
        "make what is given there `async def`, and await the call, or give it the sync connection, as with "
        "`await (await session.connection()).run_sync(fill)`"
    )


@pytest.mark.parametrize(
    ("before", "run"),
    [
        ("def fill(conn: Connection):\n    conn.scalar(1)\n", "check(session, fill)"),
        ("def fill(conn: Connection, name):\n    conn.scalar(1)\n", "check(session, partial(fill, name='a'))"),
        (
            "def fill(conn: Connection):\n    conn.scalar(1)\ndef count(conn):\n    return 1\n",
            "check(session, count)\n    check(session, fill)",
        ),
    ],
)
def test_a_parameter_that_gets_a_function_on_a_sync_connection(tmp_path: Path, before: str, run: str) -> None:
    """Such a function is left alone and has no finding of its own: the call of the parameter has the entry."""
    before = (
        f"from functools import partial\nfrom sqlalchemy import Connection\n{before}"
        "def check(session: Session, fill):\n    fill(session.connection())\n"
    )
    [entry] = converted_test(tmp_path, run, before=before).entries
    assert entry.code == "CV011"
    assert "gives an async connection to its parameter `fill`, and does not await it" in entry.message


@pytest.mark.parametrize(
    "lines",
    [
        ("await (await session.connection()).run_sync(check, fill)",),
        ("await session.run_sync(lambda sync: check(sync.connection(), fill))",),
    ],
)
def test_a_parameter_that_gets_the_sync_connection(tmp_path: Path, lines: tuple[str, ...]) -> None:
    """Inside `run_sync` the function gets the connection that it needs."""
    body = "".join(f"    {line}\n" for line in lines)
    source = (
        "from sqlalchemy import Connection\nfrom sqlalchemy.ext.asyncio import AsyncSession\n"
        "def fill(conn: Connection):\n    conn.scalar(1)\ndef check(conn: Connection, step):\n    step(conn)\n"
        f"async def test_it(session: AsyncSession):\n{body}"
    )
    assert convert_files(tmp_path, {"tests/test_it.py": source, "src/app/m.py": ""}).entries == []
