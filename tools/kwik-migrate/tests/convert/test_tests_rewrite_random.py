"""
Random tests with clients, tasks and mocks, converted and then run by pytest.

They use the stand-ins of ``test_tests_rewrite_runs``. Each test passes as it is written, with 1.x. Once converted it
runs with 2.0, where a coroutine that nothing awaits is an error, and passes when no entry is about it or what it uses.
"""

import random
from pathlib import Path
from textwrap import dedent

import pytest
from kwik_migrate.convert.analysis import Analysis
from kwik_migrate.convert.config import Config

from .conftest import analyse_, write_files
from .snippets import convert_files
from .test_tests_graph import of_tests
from .test_tests_graph_random import node_id, reported_tests, run
from .test_tests_rewrite_runs import APP, write_libraries

SEEDS = 12
IMPORTS = """
import functools
from contextlib import contextmanager, nullcontext
from unittest.mock import DEFAULT, MagicMock, Mock, patch
import pytest
from fastapi.testclient import TestClient
from kwik.testing import IdentityAwareTestClient
from app import services, tasks
from app.api import get_mailer
from app.crud import crud_books
from app.services import mailer
from app.tasks import make
"""
HELPERS = """
def read(c, path="/"): return c.get(path)
def read_twice(c): return read(c), read(c)
def read_as(ident): return ident.get_as(None, "/")
def run_task(number): return make(number)
def fake(*_, **__): return 5
def five(c):
    c.get("/")
    return 5
def make_mock(value): return MagicMock(return_value=value)
class Api:
    def __init__(self, client): self.client = client
    def read(self): return self.client.get("/")
    @property
    def index(self): return "/"
class Base0:
    def fetch(self, c): return c.request("GET", "/")
@contextmanager
def as_user(c):
    c.headers["X-Name"] = "user"
    yield c
    c.headers.clear()
def through(c): return as_user(c)
class Entering:
    def __init__(self, c): self.c = c
    def __enter__(self): return self.c
    def __exit__(self, *_): ...
"""
HELPED = "Api, Base0, Entering, as_user, fake, five, make_mock, read, read_as, read_twice, run_task, through"
MANAGERS = ("as_user", "through", "Entering", "nullcontext")
"""What makes a context manager that gives the client it gets."""
TASKS_IN_A_LOOP = ["(lambda: make(3))()", "make.apply(args=[3]).get()", "max(make(n) for n in range(4))"]
"""What runs a task and has an entry where an event loop runs."""


class _Writer:
    """Writes random tests, and the fixtures that they use."""

    def __init__(self, seed: int) -> None:
        self.rng = random.Random(seed)
        self.number = 0

    def happens(self, share: float) -> bool:
        """Return True for that share of the times."""
        return self.rng.random() < share

    def conftest(self) -> str:
        """Return fixtures that give the client, or something that has it."""
        makes = self.rng.choice(
            [
                "",
                "    with TestClient(kwik_app.app) as c:\n        yield c\n",
                "    return TestClient(kwik_app.app)\n",
                "    yield TestClient(app=kwik_app.app)\n",
            ]
        )
        scope = self.rng.choice(["", "()", "(scope='function')", "(name='client')"])
        if self.happens(0.1):  # it is reported, and every test with a client
            scope = "(scope='session')"
        name = "made" if "name" in scope else "client"
        own = f"@pytest.fixture{scope}\ndef {name}(kwik_app):\n{makes}" if makes else ""
        give = self.rng.choice(["return", "yield"])
        manager, entered = self.rng.choice(["Entering", "nullcontext"]), self.rng.choice(["login()", "logged_in"])
        return (
            f"{own}"
            "@pytest.fixture\ndef other(kwik_app):\n    return TestClient(kwik_app.app)\n"
            f"@pytest.fixture\ndef api(client):\n    {give} Api(client)\n"
            f"@pytest.fixture\ndef identity(client):\n    {give} IdentityAwareTestClient(client)\n"
            f"@pytest.fixture\ndef fetch(client):\n    def _fetch(path='/'):\n        return client.get(path)\n"
            f"    {give} _fetch\n"
            "@pytest.fixture\ndef index(client):\n    return client.get('/').json()\n"
            "@pytest.fixture\ndef login(client):\n    @contextmanager\n    def _login():\n        yield client\n"
            f"    {give} _login\n"
            f"@pytest.fixture\ndef logged_in(client):\n    {give} {manager}(client)\n"
            f"@pytest.fixture\ndef user(login, logged_in):\n    with {entered} as c:\n        yield c\n"
        )

    def client(self) -> tuple[str, list[str]]:
        """Return an expression that is kwik's client, and the fixtures it needs."""
        if self.happens(0.1):  # another one than kwik's is reported
            return self.rng.choice([("other", ["other"]), ("(client or other)", ["client", "other"])])
        found = [("client", ["client"])] * 3 + [("api.client", ["api"]), ("Api(client).client", ["client"])]
        found += [("user", ["user"])]
        return self.rng.choice(found)

    def response(self) -> tuple[str, list[str]]:
        """Return an expression that gives a response, and the fixtures it needs."""
        c, needs = self.client()
        forms = [f"{c}.get('/')", f"{c}.request('GET', '/')", f"read({c})", f"read_twice({c})[1]", f"Api({c}).read()"]
        forms += [f"[{c}.get('/') for _ in range(2)][0]", f"{c}.get(Api({c}).index)", f"Base0().fetch({c})"]
        forms += [f"IdentityAwareTestClient({c}).get_as(None, '/')", f"read_as(IdentityAwareTestClient({c}))"]
        forms += [f"getattr({c}, 'get')('/')", f"getattr(IdentityAwareTestClient({c}), 'get_as')(None, '/')"]
        if self.happens(0.1):  # these are reported
            forms = [f"(lambda: {c}.get('/'))()", f"next({c}.get('/') for _ in range(2))", f"[{c}][0].get('/')"]
            forms += [f"functools.partial({c}.get, '/')()"]
        found = [(form, needs) for form in forms]
        found += [("fetch()", ["fetch"]), ("fetch(path='/')", ["fetch"]), ("api.read()", ["api"])]
        found += [("read_as(identity)", ["identity"]), ("identity.get_as(None, '/')", ["identity"])]
        return self.rng.choice(found)

    def mocked(self) -> tuple[str, list[str]]:
        """Return a statement that replaces something and calls what uses it, and the fixtures it needs."""
        path, holder, call = self.rng.choice(
            [
                ("app.services.add_book", "services, 'add_book'", "services.add_book(None)"),
                ("app.services.mailer.send", "mailer, 'send'", "services.notify(None)"),
                ("app.crud.crud_books.create", "crud_books, 'create'", "services.add_book(None)"),
                ("app.services.one", "services, 'one'", "services.two() - 1"),
                ("app.services.load", "services, 'load'", "services.use(None)"),
            ]
        )
        values = ["MagicMock(return_value=5)", "Mock(side_effect=[5] * 9)", "MagicMock(side_effect=fake)"]
        if self.happens(0.25):  # these are reported for a coroutine
            values = ["lambda *_, **__: 5", "fake", "own", "make_mock(5)"]
        value = self.rng.choice(values)
        given = [
            "return_value=5",
            "side_effect=fake",
            "side_effect=[5] * 9",
            "wraps=fake",
            "side_effect=lambda *_, **__: 5",
        ]
        option = self.rng.choice([*given, *([value] * 3)])
        before = "own = MagicMock(return_value=5)\n" if value == "own" else ""
        if self.happens(0.15):  # right in the place of a coroutine function, when it gives what ``five`` does
            given = self.rng.choice(["lambda *_, **__: five(client)", "lambda *_, **__: five(client) + 0"])
            put = f"monkeypatch.setattr({holder}, {given})\nassert {call} == 5\nmonkeypatch.undo()"
            return put, ["monkeypatch", "client"]
        if "one" not in path and self.happens(0.15):  # reported, unless the mock says what it returns
            more = self.rng.choice(
                [
                    *("", ", return_value=MagicMock()", ", new_callable=MagicMock, return_value=Mock()"),
                    *(", MagicMock()", ", new=Mock(return_value=MagicMock())"),
                ]
            )
            use = self.rng.choice(["mock.return_value.label", "one = mock.return_value\n    one.label"])
            use = f"{use}.return_value = 5\n    assert {call}.label() == 5"
            return f"with patch('{path}'{more}) as mock:\n    {use}", []
        if option == value and self.happens(0.5):
            target = self.rng.choice([f"'{path}'", holder])
            # A later statement may use what is replaced.
            put = f"monkeypatch.setattr({target}, {value})\nassert {call} == 5\nmonkeypatch.undo()"
            return f"{before}{put}", ["monkeypatch"]
        patched = self.rng.choice([f"patch('{path}', {option})", f"patch.object({holder}, {option})"])
        if self.happens(0.2):
            return f"{before}started = {patched}\nstarted.start()\nassert {call} == 5\nstarted.stop()", []
        return f"{before}with {patched}:\n    assert {call} == 5", []

    def given(self) -> tuple[str, list[str]]:
        """Return a statement that gives a mock to the code it tests."""
        spec = self.rng.choice(["spec=mailer, ", "spec=services.Mailer, "])
        if self.happens(0.25):  # these are reported
            spec = ""
        mock = f"MagicMock({spec}**{{'send.return_value': 5}})"
        if self.happens(0.3):
            put = "app.dependency_overrides[get_mailer] = give\nassert client.get('/send').json() == 5"
            made = f"def give(): return {mock}\napp = kwik_app.app\n{put}\napp.dependency_overrides.clear()"
            return made, ["client", "kwik_app"]
        if self.happens(0.2):
            made = f"sender = services.Sender(mailer)\nsender.by = {mock}"
            return f"{made}\nassert sender.run() == 5", []
        call = self.rng.choice(["services.deliver({}, None)", "services.Sender({}).run()"])
        if self.happens(0.5):
            return f"own = {mock}\nassert {call.format('own')} == 5", []
        return f"assert {call.format(mock)} == 5", []

    def statement(self) -> tuple[str, list[str]]:
        """Return something that a test does, and the fixtures it needs."""
        self.number += 1
        if self.happens(0.35):
            return self.mocked()
        if self.happens(0.15):
            return self.given()
        if self.happens(0.2):
            run_by = self.rng.choice(["make(3)", "make.run(3)", "tasks.make(3)", "run_task(3)"] * 3 + TASKS_IN_A_LOOP)
            return f"assert {run_by} == 3", []
        if self.happens(0.1):
            (c, needs), name = self.client(), f"c{self.number}"
            given = [(f"{self.rng.choice(MANAGERS)}({c})", needs), ("login()", ["login"]), ("logged_in", ["logged_in"])]
            manager, needs = self.rng.choice(given)
            return f"with {manager} as {name}:\n    assert {name}.get('/').status_code == 200", needs
        value, needs = self.response()
        forms = [
            f"assert {value}.json() == 'index'",
            f"one{self.number} = {value}\nassert one{self.number}.status_code == 200",
            f"with pytest.raises(ZeroDivisionError):\n    {value}.status_code / 0",
            f"c = {value}\nassert c.json() == 'index'",
        ]
        return self.rng.choice([*((form, needs) for form in forms), ("assert index == 'index'", ["index"])])

    def test(self, name: str, *, in_class: bool = False) -> str:
        """Return a test."""
        found = [self.statement() for _ in range(self.rng.randint(1, 3))]
        needs = [*(["self"] if in_class else []), *(need for _, own in found for need in own)]
        indent = "        " if in_class else "    "
        body = "".join(f"{indent}{line}\n" for text, _ in found for line in text.split("\n"))
        return f"{indent[4:]}def {name}({', '.join(dict.fromkeys(needs))}):\n{body}"


def random_project(seed: int) -> dict[str, str]:
    """Return the files of a project with random tests."""
    writer = _Writer(seed)
    header = f"{IMPORTS}from tests.helpers import {HELPED}\n"
    own = "".join(writer.test(f"test_{number}") for number in range(8))
    own += (
        "class TestIn(Base0):\n    client: TestClient\n    @pytest.fixture(autouse=True)\n"
        "    def setup(self, client):\n        self.client = client\n"
        "    def test_own(self):\n        assert self.fetch(self.client).json() == 'index'\n"
    )
    own += "".join(writer.test(f"test_{number}", in_class=True) for number in range(3))
    files = {name: dedent(text) for name, text in APP.items()}
    return files | {
        "tests/helpers.py": f"{IMPORTS}{HELPERS}",
        "tests/conftest.py": f"{files['tests/conftest.py']}{header}{writer.conftest()}",
        "tests/test_a.py": f"{header}{own}",
    }


def holders(analysis: Analysis, places: set[tuple[Path, int]]) -> set[str]:
    """Return the functions around some lines."""
    symbols = analysis.facts.symbols
    return {
        info.name
        for info in symbols.functions.values()
        for path, line in places
        if symbols.index.modules[info.module].path == path and info.span.line <= line <= info.span.end_line
    }


@pytest.mark.parametrize("seed", range(SEEDS))
def test_a_random_project_of_tests(tmp_path: Path, seed: int) -> None:
    """Every test passes before, and after when nothing it uses is reported."""
    project, files = tmp_path / "project", random_project(seed)
    write_files(project, files)
    before, said = run(project, write_libraries(tmp_path / "one", is_async=False))
    assert before, said
    assert all(before.values()), said
    analysis = analyse_(project)

    result = of_tests(convert_files(project, files))
    about = {(entry.path, entry.line) for entry in result.entries if entry.code != "CV082"}
    reported = reported_tests(analysis, Config.load(project), is_certain=False, others=holders(analysis, about))
    # Where one client is made by hand for several tests, that may be every test.
    assert reported < before.keys() or "(scope='session')" in files["tests/conftest.py"], said
    library = write_libraries(tmp_path / "two", is_async=True)
    after, said = run(project, library, *(f"--deselect={node_id(test)}" for test in sorted(reported)))
    assert after == dict.fromkeys(before.keys() - reported, True), said
