"""Tests for functions out of a module that the code loads itself, and that get an async session or connection."""

from pathlib import Path

import pytest

from .snippets import Project, convert_files

LOADING = """import importlib, importlib.util, runpy
from functools import cache
from importlib import import_module
from importlib.machinery import SourceFileLoader
import pytest
from sqlalchemy.orm import Session
from vendor import audit, make_step

def load():
    spec = importlib.util.spec_from_file_location("revision_7", "alembic/versions/7_fill.py")
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module
"""
REASON = "it is from a module that the code loads itself, which stays as it is, and it gets an async one"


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
    assert entry.fix == f"give it the sync one, as with `{fix}`, or make it `async def` and await the call"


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


def test_the_code_of_a_request(tmp_path: Path) -> None:
    """A route that runs a plugin has the same entry."""
    source = (
        "import importlib\nfrom sqlalchemy.orm import Session\ndef route(session: Session, name: str):\n"
        "    importlib.import_module(f'plugins.{name}').run(session)\n    session.scalar(1)\n"
    )
    [entry] = convert_files(tmp_path, {"src/app/m.py": source}).entries
    assert (entry.code, entry.line) == ("CV030", 4)


@pytest.mark.parametrize(
    "line",
    [
        "audit(session.connection())",  # a library knows what it takes
        "make_step()(session)",
        "load().fill('labels')",
        "load().Labels(session).fill()",  # an object may keep it for later
    ],
)
def test_calls_that_are_not_of_this_kind(tmp_path: Path, line: str) -> None:
    """Nothing is said of a library, of a class, and of a call without a session."""
    assert [one.code for one in converted_test(tmp_path, line).entries if one.code == "CV030"] == []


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
    ],
)
def test_right_code_of_2_0(tmp_path: Path, lines: tuple[str, ...]) -> None:
    """What an entry asks for, and a coroutine that is awaited here or later, has none."""
    body = "".join(f"    {line}\n" for line in lines)
    source = (
        f"import asyncio\nfrom sqlalchemy.ext.asyncio import AsyncSession\n{LOADING}"
        f"async def test_it(session: AsyncSession):\n{body}"
    )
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
