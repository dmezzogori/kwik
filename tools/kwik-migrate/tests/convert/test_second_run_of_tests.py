"""Tests for the tests of a project that is converted again: what is still wrong has an entry, also once one is done."""

import re
from pathlib import Path

import pytest
from kwik_migrate.convert import findings

from .conftest import write_files
from .test_second_run import run
from .test_tests_graph import APP

CONFTEST = "tests/conftest.py"
TEST_FILE = "tests/test_m.py"
SAID = re.compile(r"  # ((?:CV\w+|-)(?: (?:CV\w+|-))*)$")
PLUGIN = "pytest_plugins = ('kwik.testing.fixtures',)\n"
IMPORTS = (
    "import functools\nimport pytest\nfrom unittest.mock import AsyncMock, Mock\nfrom app import services\n"
    "from app.crud import crud_books\nfrom app.models import Book\n"
)
MAKE = (
    "@pytest.fixture\ndef make_book(admin_context):\n    def _make(title='x'):\n"
    "        return crud_books.create(obj_in=1, context=admin_context)\n    return _make\n"
)
SCOPE = (
    "from app.scopes import CONTEXT_MANAGER\n@pytest.fixture\ndef scope(session):\n    @CONTEXT_MANAGER\n"
    "    def _scope():\n        session.flush()  # CV030e CV030e -\n        yield session\n    return _scope\n"
)
SCOPES = "from contextlib import asynccontextmanager, contextmanager\n"
AWAIT_IN_IT = "`await` the call in it"
BOOK = "`app.services.add_book`"
PING = "import asyncio\nasync def ping():\n    raise KeyError\n"
RAISED = "`app.services.add_book` becomes a coroutine, and in `tests.test_m.test_a` `pytest.raises`"
REPLACES = "def test_a(monkeypatch):\n    monkeypatch.setattr(services, 'add_book', {})  # CV051e CV051e -\n"

STEPS: dict[str, tuple[str, str, dict[str, str]]] = {
    "a callback that calls what a fixture gives": (
        f"{MAKE}@pytest.fixture\ndef books(make_book):\n    return list(map(make_book, 'ab'))  # CV030e CV010e -\n",
        "def test_a(books):\n    assert books\n",
        {
            "def books": "async def books",
            "list(map(make_book, 'ab'))": "[await make_book(title) for title in 'ab']",
        },
    ),
    "a helper of the tests that calls it": (
        MAKE,
        (
            "def check(make):\n    return make()  # CV022e CV010r -\n"
            "def test_a(make_book):\n    check(make_book)  # - - CV010e\n"
            "def test_b():\n    check(object)  # - - CV010e\n"
        ),
        {"def check": "async def check", "return make()": "return await make()"},
    ),
    "a helper of the tests that gets a lambda with it": (
        MAKE,
        (
            "def check(make):\n    return make()\ndef test_a(make_book):\n"
            "    check(lambda: make_book())  # CV030e CV010r CV010e\n"
        ),
        {"def check": "async def check", "return make()": "return await make()"},
    ),
    "a test of `unittest` that becomes one of pytest": (
        MAKE,
        (
            "import unittest\nclass TestA(unittest.TestCase):\n    @pytest.fixture(autouse=True)\n"
            "    def setup(self, make_book):\n        self.make = make_book\n    def helper(self):\n"
            "        return self.make()  # CV054e CV010e -\n"
            "    def test_a(self):\n        self.helper()  # - - CV010e\n"
        ),
        {"(unittest.TestCase)": "", "def helper": "async def helper", "return self.make()": "return await self.make()"},
    ),
    "a coroutine in a test of `unittest`": (
        "",
        (
            "import unittest\nclass TestA(unittest.TestCase):\n"
            "    async def test_a(self):  # CV054e CV054e -\n        services.add_book(None)\n"
            "    async def helper(self):\n        services.add_book(None)\n"
            "    def test_b(self):\n        services.add_book(None)  # CV054e CV010e -\n"
        ),
        {
            "(unittest.TestCase)": "",
            "    def test_b(self):\n        services": "    async def test_b(self):\n        await services",
        },
    ),
    "a test of `unittest` that is awaited": (
        "",
        (
            "import unittest\nclass TestA(unittest.IsolatedAsyncioTestCase):\n"
            "    async def test_a(self):\n        services.add_book(None)\n"
            "    def test_b(self):\n        services.add_book(None)  # CV054e CV010e -\n"
        ),
        {"    def test_b(self):\n        services": "    async def test_b(self):\n        await services"},
    ),
    "a session of the tests in a test of `unittest`": (
        (
            f"{PLUGIN}from kwik.testing.fixtures import rolled_back_session\n"
            "@pytest.fixture\ndef session(engine, kwik_schema):  # CV081e - -\n"
            "    with rolled_back_session(engine) as made:\n        yield made\n"
        ),
        (
            "import unittest\nclass TestA(unittest.TestCase):\n    @pytest.fixture(autouse=True)\n"
            "    def setup(self, session):\n        self.session = session\n"
            "    def test_a(self):\n        self.session.flush()  # CV054e CV054e -\n"
        ),
        {"(unittest.TestCase)": ""},
    ),
    **{
        f"a session of the tests that the client of kwik refuses: {how}": (
            (
                f"{PLUGIN}from kwik.database import create_session\n"
                "from kwik.testing.fixtures import rolled_back_session\n"
                f"@pytest.fixture\ndef session(engine, kwik_schema):  # CV081e CV081e -\n{body}"
            ),
            "def test_a(session):\n    session.flush()\n",
            {wrong: "async with rolled_back_session(engine) as made:\n        yield made\n"},
        )
        for how, body, wrong in (
            (
                "entered",
                "    with create_session(engine) as made:\n        yield made\n",
                "async with create_async_session(engine) as made:\n        yield made\n",
            ),
            (
                "kept",
                "    made = create_session(engine)\n    made.flush()\n    yield made\n",
                "made = create_async_session(engine)\n    await made.flush()\n    yield made\n",
            ),
        )
    },
    "a session of a function that is given away, in a test of `unittest`": (
        "",
        (
            "import unittest\nfrom app.sessions import new_session, once\nclass TestA(unittest.TestCase):\n"
            "    def test_a(self):\n        found = once(new_session)\n        found.flush()  # CV054e CV054e -\n"
        ),
        {"(unittest.TestCase)": ""},
    ),
    "a generator expression with it": (
        MAKE,
        "def test_a(make_book):\n    any(make_book(title) for title in 'ab')  # CV034e CV010e -\n",
        {
            "def test_a": "async def test_a",
            "any(make_book(title) for title in 'ab')": "any([await make_book(title) for title in 'ab'])",
        },
    ),
    "a context manager that a fixture gives": (
        SCOPE,
        "def test_a(scope):\n    with scope() as found:  # - - CV022e\n        assert found\n",
        {
            "CONTEXT_MANAGER": "asynccontextmanager",
            "def _scope": "async def _scope",
            "    session.": "    await session.",
        },
    ),
    "a lambda in the place of a coroutine": (
        "",
        REPLACES.format("lambda context: 1"),
        {"lambda context: 1": "AsyncMock(return_value=1)"},
    ),
    "a function in the place of a coroutine": (
        "",
        f"def fake(context):\n    return 1\n{REPLACES.format('fake')}",
        {"def fake": "async def fake"},
    ),
    "a lambda in the place of a `partial` of a coroutine": (
        "",
        (
            "from app import bound\ndef test_a(monkeypatch):\n"
            "    monkeypatch.setattr(bound, 'add', lambda: 1)  # CV051e CV051e -\n"
            "    monkeypatch.setattr(bound, 'plain', lambda: 1)\n"
            "    monkeypatch.setattr(bound, 'make', lambda: 1)\n"
        ),
        {"lambda: 1)  # CV051": "AsyncMock(return_value=1))  # CV051"},
    ),
    "a plain mock for two functions": (
        "",
        (
            "def test_a(monkeypatch):\n    both = Mock(return_value=1)\n"
            "    monkeypatch.setattr(services, 'add_book', both)  # CV051e CV051e -\n"
            "    monkeypatch.setattr(services, 'other', both)\n"
        ),
        {" both)  # CV051": " AsyncMock(return_value=1))  # CV051"},
    ),
    "a plain mock in an attribute": (
        "",
        (
            "async def fake(context):\n    return 1\n"
            "class TestA:\n    @pytest.fixture(autouse=True)\n    def setup(self):\n"
            "        self.add = Mock(return_value=1)\n        self.right = Mock(side_effect=fake)\n"
            "    def test_a(self, monkeypatch):\n"
            "        monkeypatch.setattr(services, 'add_book', self.add)  # CV051e CV051e -\n"
            "    def test_b(self, monkeypatch):\n"
            "        monkeypatch.setattr(services, 'add_book', self.right)  # CV050r - -\n"
        ),
        {"self.add = Mock(": "self.add = AsyncMock("},
    ),
    "a plain mock of a fixture": (
        (
            "async def fake(context):\n    return 1\n@pytest.fixture\ndef add():\n    return Mock(return_value=1)\n"
            "@pytest.fixture\ndef right():\n    return Mock(side_effect=fake)\n"
        ),
        (
            "def test_a(add, monkeypatch):\n"
            "    monkeypatch.setattr(services, 'add_book', add)  # CV051e CV051e -\n"
            "def test_b(right, monkeypatch):\n    monkeypatch.setattr(services, 'add_book', right)  # CV050r - -\n"
        ),
        {"return Mock(return_value=1)": "return AsyncMock(return_value=1)"},
    ),
    "a plain mock that gets its name there": (
        "",
        (
            "def test_a(monkeypatch):\n"
            "    monkeypatch.setattr(services, 'add_book', add := Mock())  # CV051e CV051e -\n"
            "    add.assert_not_called()\n"
        ),
        {"add := Mock()": "add := AsyncMock()"},
    ),
    "a class of plain mocks in a test that is left": (
        "",
        (
            "from unittest.mock import patch\nfrom app.kept import total\n"
            "def test_a(session):  # CV054e CV054e -\n    total(session)\n"
            "    with patch.object(services, 'add_book', new_callable=Mock):  # CV051e CV051e -\n        assert 1\n"
        ),
        {"session)": "sync_session)", "new_callable=Mock": "new_callable=AsyncMock"},
    ),
    "a plain mock in a test that is left": (
        "",
        (
            "from app.kept import total\ndef test_a(monkeypatch, session):  # CV054e CV054e -\n    total(session)\n"
            "    monkeypatch.setattr(services, 'add_book', Mock(return_value=1))  # CV051e CV051e -\n"
        ),
        {"session)": "sync_session)", " Mock(": " AsyncMock("},
    ),
    "an async callable in the place of one of kwik": (
        f"{PLUGIN}{MAKE}@pytest.fixture\ndef role_factory():  # CV081e CV081e -\n    return make\n",
        "def test_a(role_factory, make_book):\n    make_book()\n    role_factory()  # - - CV010e\n",
        {"    return make\n": "    async def _make():\n        return 1\n    return _make\n"},
    ),
    **{
        f"what a function raises: {function}": (
            (
                f"{PLUGIN}from app.shelves import Shelves\n@pytest.fixture\ndef shelves(admin_context):\n"
                "    return Shelves(admin_context)\n"
            ),
            (
                "from app.main import app\nfrom app.shelves import Shelves\n"
                f"def test_a(session, client, admin_context, shelves):\n    {function}  # CV022e CV022e -\n"
            ),
            {"def test_a": "async def test_a", function: f"with {way}:\n        await {call}"},
        )
        for function, way, call in (
            (
                "pytest.raises(ValueError, services.add_book, admin_context)",
                "pytest.raises(ValueError)",
                "services.add_book(admin_context)",
            ),
            (
                "pytest.raises(ValueError, services.add_book, context=admin_context)",
                "pytest.raises(ValueError)",
                "services.add_book(context=admin_context)",
            ),
            ("pytest.raises(ValueError, shelves.add, 1)", "pytest.raises(ValueError)", "shelves.add(1)"),
            (
                "pytest.raises(ValueError, Shelves(admin_context).add, 1)",
                "pytest.raises(ValueError)",
                "Shelves(admin_context).add(1)",
            ),
            (
                "pytest.raises(ValueError, lambda: shelves.add(1))",
                "pytest.raises(ValueError)",
                "shelves.add(1)",
            ),
            (
                "pytest.raises(ValueError, functools.partial(services.add_book, admin_context))",
                "pytest.raises(ValueError)",
                "services.add_book(admin_context)",
            ),
            (
                "pytest.raises((ValueError, OSError), session.flush)",
                "pytest.raises((ValueError, OSError))",
                "session.flush()",
            ),
            ("pytest.raises(ValueError, client.get, '/')", "pytest.raises(ValueError)", "client.get('/')"),
            ("pytest.warns(UserWarning, shelves.add, 1)", "pytest.warns(UserWarning)", "shelves.add(1)"),
            ("pytest.deprecated_call(shelves.add, 1)", "pytest.deprecated_call()", "shelves.add(1)"),
        )
    },
    "a table of functions that a test gets one by one": (
        "",
        (
            "from app.counting import one, two\nCASES = [(one, 1), pytest.param(two, 2, id='b')]  # CV022e CV022e -\n"
            "@pytest.mark.parametrize('function', [one, two])  # CV022e CV022e -\n"
            "def test_a(session, function):\n    assert function(session)\n"
            "@pytest.mark.parametrize(('function', 'expected'), CASES)\n"
            "def test_b(session, function, expected):\n    assert function(session) == expected\n"
        ),
        {"def test_": "async def test_", "assert function(session)": "assert await function(session)"},
    ),
    "what a method of an object of the class raises": (
        PLUGIN,
        (
            "from app.shelves import Shelves\nclass TestA:\n    @pytest.fixture(autouse=True)\n"
            "    def setup(self, admin_context):\n        self.shelves = Shelves(admin_context)\n"
            "    def test_a(self):\n        pytest.raises(ValueError, self.shelves.add, 1)  # CV022e CV022e -\n"
        ),
        {
            "def test_a": "async def test_a",
            "pytest.raises(ValueError, self.shelves.add, 1)": (
                "with pytest.raises(ValueError):\n            await self.shelves.add(1)"
            ),
        },
    ),
    **{
        f"what a test of `unittest` expects: {method}": (
            PLUGIN,
            (
                "import unittest\nfrom app.shelves import Shelves\nclass TestA(unittest.TestCase):\n"
                "    @pytest.fixture(autouse=True)\n    def setup(self, admin_context):\n"
                "        self.shelves = Shelves(admin_context)\n    def test_a(self):\n"
                f"        self.{method}, self.shelves.add, 1)  # CV054e CV054e -\n"
            ),
            {
                "(unittest.TestCase)": "",
                "def test_a": "async def test_a",
                f"self.{method}, self.shelves.add, 1)": f"with {way}:\n            await self.shelves.add(1)",
            },
        )
        for method, way in (
            ("assertRaises(ValueError", "pytest.raises(ValueError)"),
            ("assertRaisesRegex(ValueError, 'x'", "pytest.raises(ValueError, match='x')"),
            ("assertWarns(UserWarning", "pytest.warns(UserWarning)"),
        )
    },
    "a dependency that a lambda takes the place of": (
        PLUGIN,
        (
            "from app.main import app, get_book\ndef own():\n    return crud_books.get(entity_id=1, context=None)\n"
            "def test_a(client):\n    app.dependency_overrides[get_book] = lambda: own()  # CV030e CV010r -\n"
            "    assert client.get('/').json()\n"
        ),
        {"lambda: own()": "own"},
    ),
}
"""
What a test does wrong, and what somebody corrects of it.

A comment has the codes of the entries of its line in the first run, in a second one, and in one after the correction.
"""
OTHERS = APP | {
    "src/app/kept.py": "from sqlalchemy.orm import Session\ndef total(s: Session):\n    return s.scalar(1)\n",
    "src/app/scopes.py": SCOPES,
    "src/app/bound.py": (
        "from functools import partial\nfrom app import services\nfrom app.shelves import Shelves\n"
        "def one(n):\n    return n\nadd = partial(services.add_book, None)\nplain = partial(one, 1)\n"
        "make = partial(Shelves, None)\n"
    ),
    "src/app/counting.py": (
        "from fastapi import APIRouter\nfrom sqlalchemy.orm import Session\nrouter = APIRouter()\n"
        "def one(session: Session):\n    return session.scalar(1)\ndef two(session: Session):\n"
        "    return session.scalar(2)\n@router.get('/')\ndef route(session: Session):\n"
        "    return one(session), two(session)\n"
    ),
    "src/app/shelves.py": (
        "from app.crud import crud_books\nfrom kwik.crud import UserCtx\nclass Shelves:\n"
        "    def __init__(self, context: UserCtx):\n        self.context = context\n    def add(self, book):\n"
        "        return crud_books.create(obj_in=book, context=self.context)\n"
    ),
    "src/app/sessions.py": (
        "from fastapi import APIRouter\nfrom kwik.database import create_engine, create_session\nrouter = APIRouter()\n"
        "engine = create_engine('x')\ndef new_session():\n    return create_session(engine)\ndef once(make):\n"
        "    return make()\n@router.get('/')\ndef route():\n    return new_session().flush()\n"
    ),
    "src/app/main.py": (
        "from fastapi import Depends, FastAPI\nfrom app.crud import crud_books\napp = FastAPI()\ndef get_book():\n"
        "    return crud_books.get(entity_id=1, context=None)\n@app.get('/')\ndef root(book=Depends(get_book)):\n"
        "    return book\n"
    ),
    "pyproject.toml": '[tool.kwik-migrate]\nkeep_sync = ["app.kept"]\n',
}


def said(root: Path, number: int) -> list[tuple[str, int, str]]:
    """Return what the comments in the tests say of a run: the first one, the second or the last."""
    found = []
    for name in (CONFTEST, TEST_FILE):
        for line, text in enumerate((root / name).read_text().splitlines(), start=1):
            if (match := SAID.search(text)) and (code := match[1].split()[number]) != "-":
                found.append((Path(name).stem, line, code))
    return found


@pytest.mark.parametrize("kind", STEPS)
def test_what_is_wrong_in_tests_until_somebody_corrects_it(tmp_path: Path, kind: str) -> None:
    """The second run says it again, and what follows from a correction is corrected or named."""
    conftest, test, edits = STEPS[kind]
    conftest = conftest.replace("CONTEXT_MANAGER", "contextmanager")
    write_files(tmp_path, OTHERS | {CONFTEST: IMPORTS + conftest, TEST_FILE: IMPORTS + test})
    for number in range(2):
        result, entries = run(tmp_path)
        assert [one for one in entries if one[0] in {"conftest", "test_m"}] == said(tmp_path, number)
    assert result.sources == {}
    changed = 0
    for old, new in edits.items():
        for path in (tmp_path / CONFTEST, tmp_path / TEST_FILE):
            text = path.read_text()
            changed += text.count("contextmanager" if old == "CONTEXT_MANAGER" else old)
            path.write_text(text.replace("contextmanager" if old == "CONTEXT_MANAGER" else old, new))
    assert changed >= len(edits)
    _, entries = run(tmp_path)
    assert [one for one in entries if one[0] in {"conftest", "test_m"}] == said(tmp_path, 2)


RATES = """import asyncio
import httpx
async def fetch(code):
    async with httpx.AsyncClient() as client:
        return (await client.get(code)).text
async def wait(seconds):
    await asyncio.sleep(seconds)
    return seconds
async def plain(code):
    return code
"""


HANDS_ON = """def helper(code):
    return CALLED(code)  # CV010e
@pytest.fixture
def given():
    return CALLED(1)  # CV010e
async def test_right():
    assert await CALLED(1)
"""
TAKES_FOR_PLAIN = [
    "def test_a():\n    assert CALLED(1) == 1  # CV010e\n",
    """class TestIt(unittest.TestCase):
    def helper(self, code):
        return CALLED(code)  # CV010e
    def test_b(self):
        self.assertEqual(self.helper(1), 1)
""",
]


@pytest.mark.parametrize("name", ["fetch", "wait", "plain"])
@pytest.mark.parametrize("use", TAKES_FOR_PLAIN)
def test_what_tests_call_of_what_somebody_made_a_coroutine(tmp_path: Path, name: str, use: str) -> None:
    """They are named whatever it awaits, once one of them takes what it gives for a plain value."""
    start = f"{IMPORTS}import unittest\nfrom app.rates import {name}\n"
    test = f"{start}{HANDS_ON}{use}".replace("CALLED", name)
    write_files(tmp_path, OTHERS | {"src/app/rates.py": RATES, CONFTEST: PLUGIN, TEST_FILE: test})
    for _ in range(2):
        _, entries = run(tmp_path)
        assert [one for one in entries if one[0] == "test_m"] == said(tmp_path, 0)
    write_files(tmp_path, {TEST_FILE: f"{start}{HANDS_ON}".replace("CALLED", name)})
    assert [one for one in run(tmp_path)[1] if one[0] == "test_m"] == []


RESULTS = (
    "from sqlalchemy import select\nfrom app.repo import Repository\n"
    "def rows(session):\n    return session.scalars(select(1)).all()  # CV022e CV022e\n"
    "def of_unknown(thing):\n    return thing.all()  # CV010r CV010r\n"
    "def test_a(session):\n    assert session.scalars(select(1)).all() == []\n"
    "    assert session.execute(select(1)).scalars().all() == []\n"
    "    assert session.execute(select(1)).unique().scalars().all() == []\n"
    "    found = session.scalars(select(1))\n    assert found.all() == rows(session)\n"
    "    assert of_unknown(1) == Repository(session).all()\n"
    "    assert Repository(session).execute(1).all()  # CV010r CV010r\n"
)


HELPER = (
    "from sqlalchemy import select\ndef rows_of(session):\n    return session.scalars(select(1))  # CV022e CV022e\n"
    "def of_unknown(session):\n    return made(session)\n"
    "def test_a(session):\n    assert rows_of(session).all() == []\n"
    "    assert of_unknown(session).all() == []  # CV010r CV010r\n"
)


def test_the_result_of_a_statement_that_a_helper_runs(tmp_path: Path) -> None:
    """The helper has the entry, and the ``all`` of what it gives is no coroutine."""
    repo = (
        "from fastapi import APIRouter\nfrom sqlalchemy import select\nfrom sqlalchemy.orm import Session\n"
        "router = APIRouter()\nclass Repository:\n    def __init__(self, session: Session):\n"
        "        self.session = session\n    def all(self):\n        return self.session.scalars(select(1)).all()\n"
        "@router.get('/')\ndef route(session: Session):\n    return Repository(session).all()\n"
    )
    write_files(tmp_path, OTHERS | {"src/app/repo.py": repo, CONFTEST: PLUGIN, TEST_FILE: HELPER})
    for number in range(2):
        _, entries = run(tmp_path)
        assert [one for one in entries if one[0] in {"repo", "test_m"}] == said(tmp_path, number)


def test_the_result_of_a_statement_next_to_a_repository(tmp_path: Path) -> None:
    """The ``all`` of what a session gives is no coroutine, although a class of the project has one of that name."""
    repo = (
        "from fastapi import APIRouter, Depends\nfrom sqlalchemy import select\nfrom sqlalchemy.orm import Session\n"
        "router = APIRouter()\nclass Repository:\n    def __init__(self, session: Session):\n"
        "        self.session = session\n    def all(self):\n        return self.session.scalars(select(1)).all()\n"
        "    def execute(self, number):\n        self.session.flush()\n        return made(number)\n"
        "@router.get('/')\ndef route(session: Session):\n    Repository(session).execute(1)\n"
        "    return Repository(session).all()\n"
    )
    write_files(tmp_path, OTHERS | {"src/app/repo.py": repo, CONFTEST: PLUGIN, TEST_FILE: RESULTS})
    for number in range(2):
        _, entries = run(tmp_path)
        assert [one for one in entries if one[0] in {"repo", "test_m"}] == said(tmp_path, number)


RUNNING = """from kwik.database import create_engine, create_session, session_scope
from app.crud import crud_books
engine = create_engine('x')
def load(context, title='x'):
    return crud_books.create(obj_in=title, context=context)
def with_retry(function, *args):
    for _ in range(3):
        try:
            return function(*args)
        except OSError:
            continue
    return None
def run_command(command, *args):
    with session_scope(session=create_session(engine)) as session:
        return command(session, *args)
EXPORTERS = {'a': load}
OTHERS = {'a': str}
def export(kind, context):
    return EXPORTERS[kind](context)
"""


@pytest.mark.parametrize(
    ("test", "expected"),
    [
        (
            "def test_a(admin_context):\n    pytest.raises((KeyError, OSError), services.add_book, admin_context)\n",
            (
                f"{RAISED} calls it without awaiting it",
                "write `with pytest.raises((KeyError, OSError)):` and `await` the call in it, in an `async def` test",
            ),
        ),
        (
            (
                "def test_a(admin_context):\n    services.add_book(admin_context)\n"
                "    pytest.raises(KeyError, services.add_book, None)\n"
            ),
            (
                f"{RAISED} calls it without awaiting it",
                "write `with pytest.raises(KeyError):` and `await` the call in it",
            ),
        ),
        (
            (
                "import unittest\nclass TestA(unittest.TestCase):\n    def test_a(self):\n"
                "        self.assertRaisesRegex(KeyError, 'x', services.add_book, None)\n"
            ),
            (
                "`tests.test_m.TestA.test_a` uses `app.services.add_book`: it becomes async, and the test stays sync",
                f"{findings.FIX_UNITTEST}; and write `with pytest.raises(KeyError, match='x'):` and {AWAIT_IN_IT}",
            ),
        ),
        ("def test_a():\n    pytest.raises(KeyError, int, 'x')\n    pytest.raises(KeyError)\n", None),
        ("def test_a():\n    pytest.raises(KeyError, lambda: {}['a'])\n", None),
        ("def own():\n    raise KeyError\ndef test_a():\n    pytest.raises(KeyError, own)\n", None),
        # The lambda runs the coroutine itself.
        (f"{PING}def test_a():\n    pytest.raises(KeyError, lambda: asyncio.run(ping()))\n", None),
        (
            (
                f"{PING}def test_a():\n    loop = asyncio.new_event_loop()\n"
                "    pytest.raises(KeyError, lambda: loop.run_until_complete(ping()))\n"
            ),
            None,
        ),
        (
            (
                f"{PING}import unittest\nclass TestA(unittest.TestCase):\n    def test_a(self):\n"
                "        self.assertRaises(KeyError, lambda: asyncio.run(ping()))\n"
            ),
            None,
        ),
        (
            f"{PING}def test_a():\n    pytest.raises(KeyError, lambda: ping())\n",
            (
                (
                    "`tests.test_m.ping` is a coroutine, and in `tests.test_m.test_a` `pytest.raises` calls it without "
                    "awaiting it"
                ),
                "write `with pytest.raises(KeyError):` and `await` the call in it, in an `async def` test",
            ),
        ),
        # A test that gets the function from ``parametrize``.
        (
            (
                "@pytest.mark.parametrize('function', [services.add_book, int])\n"
                "def test_a(function, admin_context):\n    pytest.raises(KeyError, function, admin_context)\n"
            ),
            (
                f"{RAISED} calls it without awaiting it",
                "write `with pytest.raises(KeyError):` and `await` the call in it, in an `async def` test",
            ),
        ),
    ],
)
def test_what_to_write_for_a_function_that_is_expected_to_raise(
    tmp_path: Path, test: str, expected: tuple[str, str] | None
) -> None:
    """Nothing awaits it in ``pytest.raises(E, function)``, so nothing is raised."""
    write_files(tmp_path, OTHERS | {CONFTEST: PLUGIN, TEST_FILE: IMPORTS + test})
    result, _ = run(tmp_path)
    found = [(one.message, one.fix) for one in result.entries if one.path.name == "test_m.py"]
    assert found == ([] if expected is None else [expected])


@pytest.mark.parametrize(
    ("test", "base", "expected"),
    [
        (
            "async def test_a(self): ...",
            "TestCase",
            (
                "`tests.test_m.TestA.test_a` is a coroutine in a class of `unittest`, which does not await a test",
                "write it as a plain test function or class, with the fixtures of kwik",
            ),
        ),
        ("async def test_a(self): ...", "IsolatedAsyncioTestCase", None),
        (
            "def test_a(self): services.add_book(None)",
            "TestCase",
            (
                "`tests.test_m.TestA.test_a` uses `app.services.add_book`: it becomes async, and the test stays sync",
                findings.FIX_UNITTEST,
            ),
        ),
        (
            "def test_a(self): services.add_book(None)",
            "IsolatedAsyncioTestCase",
            (
                "`tests.test_m.TestA.test_a` uses `app.services.add_book`: it becomes async, and the test stays sync",
                (
                    "make it an `async def`, which `IsolatedAsyncioTestCase` awaits, in an event loop of its own; as a "
                    "plain test function or class it runs in the event loop of the fixtures of kwik"
                ),
            ),
        ),
        (
            "def test_a(self):\n        def inner(): services.add_book(None)\n        inner()",
            "TestCase",
            (
                f"`tests.test_m.TestA.test_a.<locals>.inner` uses {BOOK}: it becomes async, and the test stays sync",
                findings.FIX_UNITTEST,
            ),
        ),
    ],
)
def test_what_to_do_about_a_test_of_unittest(
    tmp_path: Path, test: str, base: str, expected: tuple[str, str] | None
) -> None:
    """No ``async def`` helps where nothing awaits it."""
    source = f"{IMPORTS}import unittest\nclass TestA(unittest.{base}):\n    {test}\n"
    write_files(tmp_path, OTHERS | {CONFTEST: PLUGIN, TEST_FILE: source})
    result, _ = run(tmp_path)
    found = [(one.message, one.fix) for one in result.entries if one.path.name == "test_m.py"]
    assert found == ([] if expected is None else [expected])


@pytest.mark.parametrize(
    ("base", "count"),
    [
        ("aiounittest.AsyncTestCase", 0),
        ("django.test.TestCase", 0),
        ("unittest.TestCase", 1),
        ("unittest.case.TestCase", 1),
    ],
)
def test_a_coroutine_in_a_class_of_tests(tmp_path: Path, base: str, count: int) -> None:
    """Only of ``unittest`` itself it is known that it awaits no test: a library may have a class that does."""
    module = base.rpartition(".")[0]
    source = f"import {module}\nclass Base({base}): ...\nclass TestA(Base):\n    async def test_a(self): ...\n"
    write_files(tmp_path, OTHERS | {CONFTEST: PLUGIN, TEST_FILE: source})
    result, _ = run(tmp_path)
    assert [one.code for one in result.entries if one.path.name == "test_m.py"] == ["CV054"] * count


def test_a_plain_function_for_what_awaits_it_only_at_times(tmp_path: Path) -> None:
    """It is right where the wrapper calls it without ``await``, also when it is a lambda."""
    both = "async def both(function, wait):\n    if wait:\n        return await function()\n    return function()\n"
    test = (
        "from app.running import both\ndef one():\n    return 1\nasync def test_a():\n"
        "    assert await both(lambda: 1, False)\n    assert await both(one, False)\n"
    )
    files = {"src/app/running.py": both, CONFTEST: PLUGIN, TEST_FILE: test}
    write_files(tmp_path, OTHERS | files)
    result, _ = run(tmp_path)
    assert [one for one in result.entries if one.path.name == "test_m.py"] == []


@pytest.mark.parametrize("table", ["{'titles': catalogue.titles}", "{'titles': titles}", "[catalogue.titles]"])
def test_a_plain_function_that_a_test_puts_into_a_table(tmp_path: Path, table: str) -> None:
    """The application awaits what is in the table, however that names its functions."""
    running = (
        f"from app import catalogue\nfrom app.catalogue import titles\nTABLE = {table}\n"
        "async def export(kind, context):\n    return await TABLE[kind](context)\n"
    )
    catalogue = "async def titles(context):\n    return await context.session.scalar(1)\n"
    test = (
        "from app import running\ndef plain(context):\n    return 1\nasync def later(context):\n    return 1\n"
        "def test_a(monkeypatch):\n    monkeypatch.setitem(running.TABLE, 'a', lambda context: 1)\n"
        "    monkeypatch.setitem(running.TABLE, 'b', plain)\n    monkeypatch.setitem(running.TABLE, 'c', later)\n"
    )
    files = {"src/app/running.py": running, "src/app/catalogue.py": catalogue, TEST_FILE: test}
    write_files(tmp_path, OTHERS | files | {CONFTEST: PLUGIN})
    result, _ = run(tmp_path)
    found = [(one.code, one.line, one.fix) for one in result.entries if one.path.name == "test_m.py"]
    assert found == [("CV022", line, findings.GIVE_ASYNC_TOO) for line in (7, 8)]


HANDLING = (
    "from fastapi import APIRouter\nfrom sqlalchemy.orm import Session\nrouter = APIRouter()\nHANDLERS = {}\n"
    "def handler(name):\n    def add(function):\n        HANDLERS.setdefault(name, []).append(function)\n"
    "        return function\n    return add\n"
    "def fire(name, *args):\n    for handle in HANDLERS.get(name, []):\n        handle(*args)\n"
)


@pytest.mark.parametrize(
    ("registered", "roots", "text"),
    [
        (
            (
                "@handler('own')\ndef on_own(session: Session):\n    session.flush()\n"
                "@router.get('/')\ndef route(session: Session):\n    fire('own', session)\n"
            ),
            [],
            "make what else is called there `async def`, in tests as well; or give it",
        ),
        (
            "@handler('own')\ndef on_own(context):\n    crud_books.get(entity_id=1, context=context)\n",
            [],
            "; whatever else is put there has to be a coroutine function then, in tests as well",
        ),
        (
            "@handler('own')\ndef on_own(context):\n    crud_books.get(entity_id=1, context=context)\n",
            ["app.handling.on_own"],
            "await what is called from there; whatever else is put there has to be a coroutine function then, in tests",
        ),
    ],
)
def test_what_else_is_in_a_registry(tmp_path: Path, registered: str, roots: list[str], text: str) -> None:
    """A test may put something there as well: once the application awaits it, that has to be a coroutine function."""
    source = f"{HANDLING}from app.crud import crud_books\n{registered}"
    settings = f"[tool.kwik-migrate]\nasync_roots = {roots}\n"
    write_files(tmp_path, OTHERS | {"src/app/handling.py": source, "pyproject.toml": settings, CONFTEST: PLUGIN})
    result, _ = run(tmp_path)
    [fix] = [one.fix or "" for one in result.entries if one.path.name == "handling.py"]
    assert text in fix


def test_what_tests_call_of_the_application_once_somebody_has_corrected_it(tmp_path: Path) -> None:
    """A test that calls it has an entry then, whatever it gives to it, and before only for what is a coroutine."""
    test = (
        "from app import running\nfrom app.running import export, load, run_command, with_retry\n"
        "def test_a(admin_context):\n    assert with_retry(load, admin_context)  # CV022e CV022e CV010e\n"
        "def test_b():\n    assert with_retry(  # - - CV010e\n        lambda: 1  # - - CV022e\n    )\n"
        "    assert with_retry(  # - - CV010e\n        lambda: given(1)\n    )\n"
        "def named(text):\n    return f'{text}'\n"
        "def test_e(monkeypatch):\n"
        "    monkeypatch.setitem(running.EXPORTERS, 'b', lambda context: named(context))  # - - CV022e\n"
        "    monkeypatch.setitem(running.EXPORTERS, 'c', lambda context: None)  # - - CV022e\n"
        "    monkeypatch.setitem(running.OTHERS, 'c', lambda context: None)\n"
        "    monkeypatch.setitem(running.EXPORTERS, 'd', lambda context: given(context))\n"
        "def test_c():\n    assert run_command(lambda *_: 1)\n"
        "def test_d(admin_context):\n    assert export('a', admin_context)  # - - CV010e\n"
        "@pytest.fixture\ndef done(admin_context):\n"
        "    return with_retry(load, admin_context)  # CV022e CV022e CV010e\n"
    )
    path = tmp_path / "src/app/running.py"
    write_files(tmp_path, OTHERS | {"src/app/running.py": RUNNING, CONFTEST: PLUGIN, TEST_FILE: IMPORTS + test})
    for number in range(2):
        _, entries = run(tmp_path)
        assert [one for one in entries if one[0] == "test_m"] == said(tmp_path, number)
    for old, new in {
        "def with_retry": "async def with_retry",
        "return function(*args)": "return await function(*args)",
        "def export": "async def export",
        "return EXPORTERS": "return await EXPORTERS",
    }.items():
        assert path.read_text().count(old) == 1, old
        path.write_text(path.read_text().replace(old, new))
    result, entries = run(tmp_path)
    assert [one for one in entries if one[0] == "test_m"] == said(tmp_path, 2)
    [given, *_] = [one for one in result.entries if one.code == "CV022" and one.path.name == "test_m.py"]
    text = "`lambda: 1` is no coroutine function, and `app.running.with_retry` awaits what it gives in line 9"
    assert (given.message, given.fix) == (text, "give an `async def` function in its place")
