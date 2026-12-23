"""Tests for the mocks that a test configures for a plain ``with``, where the code enters with ``async with`` in 2.0."""

from pathlib import Path

import pytest

from .snippets import convert_files

APP = {
    "src/app/m.py": "",
    "src/app/store.py": """from smtplib import SMTP
from sqlalchemy.orm import Session, sessionmaker
from fastapi import APIRouter
from app import db
router = APIRouter()
class Store:
    def __init__(self, factory: sessionmaker[Session]):
        self.factory = factory
    def write(self, name):
        with self.factory() as session:
            session.commit()
        return name
def total():
    return 1
def rows():
    with open("rows") as file:
        return file.read()
@router.get("/")
def names():
    with db.factory() as session:
        return session.scalar(1)
""",
    "src/app/db.py": "from kwik.database import create_engine, create_session_factory\n"
    "factory = create_session_factory(create_engine(1))\n",
}
HEADER = """import smtplib
from unittest.mock import AsyncMock, MagicMock, Mock, patch
import pytest
from app import db
from app.store import Store, rows, total
"""


def entries(tmp_path: Path, tests: str) -> list[tuple[int, str]]:
    """Return the entries for mocks in a module of tests, each with its line and its message."""
    done = convert_files(tmp_path, APP | {"tests/test_it.py": HEADER + tests})
    return [(one.line, one.message) for one in done.entries if one.code == "CV050" and "plain `with`" in one.message]


TABLE = "@router.get('/')\ndef route():\n    return TABLE[1]()\n"
MADE = "    session, factory = MagicMock(), MagicMock()\n"
RUN = "    assert Store(factory).write('a')\n"
SAID = "`{}` is what a plain `with` calls, and `app.store.Store.write` enters with `async with` in 2.0"


@pytest.mark.parametrize(
    ("line", "mock"),
    [
        ("session.__enter__.return_value.commit.side_effect = ValueError", "session.__enter__"),
        ("factory.return_value.__enter__.return_value = session", "factory.return_value.__enter__"),
        ("factory.return_value.__exit__.return_value = False", "factory.return_value.__exit__"),
        ("factory().__enter__ = Mock(return_value=session)", "factory().__enter__"),
        ("session = MagicMock(**{'__enter__.return_value': 1})", "__enter__"),
        ("session = MagicMock(__enter__=Mock(return_value=1))", "__enter__"),
        ("session.configure_mock(__exit__=Mock(return_value=False))", "__exit__"),
    ],
)
def test_a_mock_that_is_configured_for_a_plain_with(tmp_path: Path, line: str, mock: str) -> None:
    """The mock gives another one for `__aenter__`, and the test fails at its own assertion."""
    found = entries(tmp_path, f"def test_it():\n{MADE}    {line}\n{RUN}")
    assert found == [(8, SAID.format(mock))]


def test_code_that_somebody_corrected(tmp_path: Path) -> None:
    """Where a run knows nothing of the session, a function has its `async with` before the next one."""
    store = (
        "class Store:\n    def __init__(self, factory):\n        self.factory = factory\n"
        "    async def write(self):\n        async with self.factory() as session:\n"
        "            await session.commit()\n"
    )
    tests = (
        "from unittest.mock import MagicMock\nfrom app.own import Store\nasync def test_it():\n"
        "    factory = MagicMock()\n    factory.return_value.__enter__.return_value = 1\n"
        "    await Store(factory).write()\n"
    )
    done = convert_files(tmp_path, {"src/app/m.py": "", "src/app/own.py": store, "tests/test_it.py": tests})
    assert [(one.code, one.line) for one in done.entries] == [("CV050", 5)]


def test_what_to_do_about_it(tmp_path: Path) -> None:
    """Both methods of one mock are said once, and the fix names what is awaited."""
    tests = (
        f"def test_it():\n{MADE}    factory.return_value.__enter__.return_value = session\n"
        f"    factory.return_value.__exit__.return_value = False\n{RUN}"
    )
    done = convert_files(tmp_path, APP | {"tests/test_it.py": HEADER + tests})
    [entry] = [one for one in done.entries if one.line in {8, 9}]
    assert (entry.code, entry.severity, entry.line) == ("CV050", "review", 8)
    assert entry.fix == (
        "when it enters this mock, configure `__aenter__` and `__aexit__`: what is awaited of what they give has to be "
        "an `AsyncMock`"
    )


@pytest.mark.parametrize(
    "tests",
    [
        (
            "@pytest.fixture\ndef factory():\n    made = MagicMock()\n    made.__enter__.return_value = 1\n"
            f"    return made\ndef test_it(factory):\n{RUN}"
        ),
        (
            "def made():\n    one = MagicMock()\n\n    one.__enter__.return_value = 1\n    return one\n"
            f"def test_it():\n    factory = made()\n{RUN}"
        ),
        f"factory = MagicMock()\n\n\nfactory.__enter__.return_value = 1\ndef test_it():\n{RUN}",
        (
            "def test_it(client, monkeypatch):\n    made = MagicMock()\n    monkeypatch.setattr(db, 'factory', made)\n"
            "    made.return_value.__enter__.return_value = 1\n    client.get('/')\n"
        ),
    ],
    ids=["fixture", "helper", "module", "request"],
)
def test_where_the_mock_may_be_made(tmp_path: Path, tests: str) -> None:
    """A fixture, a helper and the module count for the tests that use them, and so does a request."""
    assert [line for line, _ in entries(tmp_path, tests)] == [9]


SMTP = "smtp.return_value.__enter__.return_value = 1"


@pytest.mark.parametrize(
    "tests",
    [
        f"def test_it(client):\n    with patch('smtplib.SMTP') as smtp:\n        {SMTP}\n        client.get('/')\n",
        f"def test_it(client):\n    with patch('app.store.SMTP') as smtp:\n        {SMTP}\n        client.get('/')\n",
        f"@patch('smtplib.SMTP')\ndef test_it(smtp, client):\n    {SMTP}\n    client.get('/')\n",
        f"def test_it(mocker, client):\n    smtp = mocker.patch('smtplib.SMTP')\n    {SMTP}\n    client.get('/')\n",
        (
            f"def test_it(client, monkeypatch):\n    smtp = MagicMock()\n    {SMTP}\n"
            "    monkeypatch.setattr(smtplib, 'SMTP', smtp)\n    client.get('/')\n"
        ),
        (
            "def test_it(client):\n    server = MagicMock()\n    server.__enter__.return_value = 1\n"
            "    with patch('smtplib.SMTP', return_value=server):\n        client.get('/')\n"
        ),
        (
            "def test_it(client):\n    with patch('smtplib.SMTP', **{'return_value.__enter__.return_value': 1}):\n"
            "        client.get('/')\n"
        ),
        f"def test_it():\n    with patch('smtplib.SMTP') as smtp:\n        {SMTP}\n        Store(rows).write('a')\n",
    ],
    ids=["with", "import", "decorator", "mocker", "monkeypatch", "result", "options", "function"],
)
def test_a_patch_of_something_else(tmp_path: Path, tests: str) -> None:
    """What is not of the project, kwik or SQLAlchemy keeps its plain `with`, whatever else the code enters."""
    assert entries(tmp_path, tests) == []


@pytest.mark.parametrize("target", ["app.db.factory", "app.store.Store", "kwik.database.session_scope"])
def test_a_patch_of_what_may_become_async(tmp_path: Path, target: str) -> None:
    """What the project, kwik or SQLAlchemy has may be entered with `async with` in 2.0."""
    tests = f"def test_it(client):\n    with patch('{target}') as smtp:\n        {SMTP}\n        client.get('/')\n"
    assert [line for line, _ in entries(tmp_path, tests)] == [8]


@pytest.mark.parametrize(
    ("used", "count"),
    [("", 0), ("@router.get('/')\ndef route():\n    return work()\n", 1), ("TABLE = {1: work}\n" + TABLE, 1)],
    ids=["nothing", "call", "table"],
)
def test_where_only_a_job_enters(tmp_path: Path, used: str, count: int) -> None:
    """An `async with` is of a request only when a route, a dependency or the like leads to it."""
    job = (
        "from fastapi import APIRouter\nfrom kwik.database import async_session_scope\nfrom app.db import factory\n"
        "router = APIRouter()\nasync def work():\n    async with async_session_scope(factory) as session:\n"
        f"        return await session.scalar(1)\n{used}"
    )
    tests = (
        "from unittest.mock import MagicMock\ndef test_it(client):\n    made = MagicMock()\n"
        "    made.__enter__.return_value = 1\n    client.get('/')\n"
    )
    files = {"src/app/m.py": "", "src/app/db.py": APP["src/app/db.py"], "src/app/job.py": job}
    done = convert_files(tmp_path, files | {"tests/test_it.py": tests})
    assert [one.code for one in done.entries if "plain `with`" in one.message] == ["CV050"] * count


@pytest.mark.parametrize(
    "tests",
    [
        # Nothing that these run enters with ``async with``.
        "def test_it():\n    lock = MagicMock()\n    lock.__enter__.return_value = 1\n    assert total()\n",
        "def test_it():\n    file = MagicMock()\n    file.__enter__.return_value = 1\n    assert rows()\n",
        # As the fix has it, and what is no configuration.
        (
            f"async def test_it():\n{MADE}    factory.return_value.__aenter__.return_value = session\n"
            "    await Store(factory).write('a')\n"
        ),
        f"def test_it():\n{MADE}{RUN}    factory.return_value.__enter__.assert_called_once()\n",
    ],
)
def test_mocks_that_are_right(tmp_path: Path, tests: str) -> None:
    """Nothing is said where the code keeps its plain ``with``, and where the mock has the methods of 2.0."""
    assert entries(tmp_path, tests) == []
