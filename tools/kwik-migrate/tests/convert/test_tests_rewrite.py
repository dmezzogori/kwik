"""Tests for the pass over tests: calls of clients and tasks, mocks, and what is left to do by hand."""

import inspect
import re
import time
from pathlib import Path
from textwrap import dedent, indent

import httpx2
import pytest
from fastapi import FastAPI
from fastapi.testclient import TestClient
from kwik_migrate.convert import names
from kwik_migrate.convert.clients import AS_A_USER
from kwik_migrate.convert.manifest import Manifest

from .conftest import analyse_, check_invariants, convert, convert_with_entries, write_files
from .snippets import Project, convert_files
from .test_tests_graph import of_tests

API_CONFTEST = "tests/api/conftest.py"
BOOKS = "tests/api/test_books.py"
CLIENTS = "tests/test_clients.py"
MOCKS = "tests/test_mocks.py"


# -- the fixture project ---------------------------------------------------------------------------------------


def found_in(convert_tests: Path, name: str, code: str) -> list[tuple[str, str]]:
    """Return the lines of a module of the fixture project that have an entry of a code, each with its severity."""
    _, entries = convert_with_entries(convert_tests)
    lines = (convert_tests / name).read_text(encoding="utf-8").splitlines()
    found = [entry for entry in entries if entry.code == code and str(entry.path).endswith(name)]
    assert all(entry.family == "test" for entry in found)
    return [(lines[entry.line - 1].strip(), entry.severity) for entry in found]


def test_asyncio_run_becomes_an_await(convert_tests: Path) -> None:
    """A fixture that becomes async awaits what it ran in an event loop of its own."""
    assert "    book = await seed()\n" in convert(convert_tests)[MOCKS]


def test_a_request_of_the_client_is_awaited(convert_tests: Path) -> None:
    """The client of kwik is an async one."""
    assert 'assert (await client.get("/books")).json()' in convert(convert_tests)[BOOKS]


def test_a_plain_client_fixture_gives_way_to_that_of_kwik(convert_tests: Path) -> None:
    """What makes a client of the application of the tests does what the fixture of kwik does."""
    out, entries = convert_with_entries(convert_tests)
    assert out[API_CONFTEST].strip() == ""
    assert not [entry for entry in entries if str(entry.path).endswith(API_CONFTEST)]


def test_a_mock_of_a_coroutine_is_an_async_one_by_itself(convert_tests: Path) -> None:
    """``patch`` looks at what it replaces."""
    assert 'with patch.object(crud_books, "create", return_value=BOOK):' in convert(convert_tests)[MOCKS]


@pytest.mark.parametrize(
    ("name", "code", "line", "severity"),
    [
        (MOCKS, "CV050", 'with patch("kwik.crud.users.get_password_hash") as hashed:', "review"),
        (MOCKS, "CV051", 'monkeypatch.setattr(crud_books, "create", lambda **_: BOOK)', "edit"),
        (MOCKS, "CV052", 'book = request.getfixturevalue("db_book")', "edit"),
        (CLIENTS, "CV056", 'r: httpx.Response = c.get("/")', "review"),
    ],
)
def test_what_is_reported(convert_tests: Path, name: str, code: str, line: str, severity: str) -> None:
    """Each is one entry, at the line that has to change."""
    assert found_in(convert_tests, name, code) == [(line, severity)]


def test_other_clients_are_reported(convert_tests: Path) -> None:
    """A client of a module, and one of another application, stay as they are: the last one works like that."""
    assert found_in(convert_tests, CLIENTS, "CV061") == [
        ("client = TestClient(app)", "edit"),
        ('assert TestClient(other_app).get("/").is_error', "review"),
    ]
    out = convert(convert_tests)[CLIENTS]
    assert "client = TestClient(app)\n" in out
    assert "def test_other_app():\n" in out
    assert "async def test_other_app" not in out


def test_the_annotation_of_a_client(convert_tests: Path) -> None:
    """It names the client of kwik where the value is that one."""
    out = convert(convert_tests)[CLIENTS]
    assert 'async def helper(c: KwikClient) -> None:\n    r: httpx.Response = await c.get("/")\n' in out
    assert "async def test_helper(client: KwikClient):\n    await helper(client)\n" in out
    assert "from kwik.testing import KwikClient\n" in out


# -- other shapes ----------------------------------------------------------------------------------------------

APP = {
    "pyproject.toml": '[tool.kwik-migrate]\nrunner = "app.runner:runner"\n',
    "src/app/models.py": """
        from kwik.models import Base
        from sqlalchemy.orm import Mapped, deferred, mapped_column, relationship
        class Book(Base):
            __tablename__ = "books"
            id: Mapped[int] = mapped_column(primary_key=True)
            title: Mapped[str]
            blurb: Mapped[str] = mapped_column(deferred=True)
            pages: Mapped[list["Page"]] = relationship()
            covers: Mapped[list["Page"]] = relationship(lazy="selectin")
            drafts: Mapped[list["Page"]] = relationship(lazy="dynamic")
            summary: Mapped[str] = deferred(mapped_column())
        class Novel(Book): ...
        class Page(Base):
            __tablename__ = "pages"
            id: Mapped[int] = mapped_column(primary_key=True)
            pages: Mapped[int]
    """,
    "src/app/crud.py": """
        from kwik.crud import AutoCRUD, UserCtx
        from pydantic import BaseModel
        from app.models import Book, Novel, Page
        class BookIn(BaseModel): ...
        class BooksCRUD(AutoCRUD[UserCtx, Book, BookIn, BookIn, int]): list_allowed_fields = set()
        class NovelsCRUD(AutoCRUD[UserCtx, Novel, BookIn, BookIn, int]): list_allowed_fields = set()
        class PagesCRUD(AutoCRUD[UserCtx, Page, BookIn, BookIn, int]): list_allowed_fields = set()
        crud_books = BooksCRUD()
        crud_novels = NovelsCRUD()
        crud_pages = PagesCRUD()
    """,
    "src/app/services.py": """
        import functools
        import logging
        from typing import Annotated
        import httpx
        from fastapi import APIRouter, Depends
        from app.crud import crud_books
        from kwik.dependencies import Session
        from kwik.database import create_session, create_engine
        from kwik.logging import logger as kwik_logger
        from kwik.security import get_password_hash
        logger = logging.getLogger(__name__)
        http = httpx.Client()
        def retry(function):
            @functools.wraps(function)
            def wrapper(*args): return function(*args)
            return wrapper
        @retry
        def load(context): return crud_books.get(entity_id=1, context=context)
        LIMIT = 3
        class Gateway:
            def __init__(self): self.sent = 0
            async def ping(self): return 1
            def send(self, context): return crud_books.create(obj_in=1, context=context)
            def name(self): return "gateway"
        def make_gateway(): return Gateway()
        gateway = make_gateway()
        unnamed = [make_gateway][0]()
        class Plain:
            def name(self): return "plain"
        plain = Plain()
        HANDLERS = {}
        def add_book(context): return crud_books.create(obj_in=1, context=context)
        def one(): return 1
        async def already(): return 1
        async def current(): return create_session(create_engine(None)).scalar(1)
        def hashed(): return get_password_hash("x")
        def hashed_later(): return crud_books.get(entity_id=1, context=None)
        def get_book(session: Session): yield session.scalar(1)
        router = APIRouter()
        @router.get("/")
        def read(book: Annotated[int, Depends(get_book)]): return book
    """,
    "src/app/sending.py": """
        from celery import Celery
        from app.services import http, kwik_logger, logger
        queue = Celery("app")
        @queue.task
        def send(): return 1
    """,
    "tests/conftest.py": """
        import pytest
        pytest_plugins = ("kwik.testing.fixtures",)
    """,
}


def converted(tmp_path: Path, **tests: str) -> Project:
    """Convert the application with modules of tests."""
    files = APP | {f"tests/{name}.py": text for name, text in tests.items()}
    return of_tests(convert_files(tmp_path, {name: dedent(text).lstrip() for name, text in files.items()}))


def converted_with(tmp_path: Path, files: dict[str, str], test: str) -> Project:
    """Convert the application with more of its modules, and one of tests; the entries are those of all of them."""
    files = APP | files | {"tests/test_a.py": test}
    return convert_files(tmp_path, {name: dedent(text).lstrip() for name, text in files.items()})


def entries_at(found: Project, name: str, source: str) -> dict[str, str]:
    """Return the entries of a module of the tests: each line of its source that has one, with the codes."""
    lines, at = dedent(source).lstrip().splitlines(), {}
    for entry in found.entries:
        if entry.path.name == f"{name}.py":
            line = lines[entry.line - 1].strip()
            at[line] = f"{at[line]} {entry.code}" if line in at else entry.code
    return at


def entries_apart(tmp_path: Path, files: dict[str, str], header: str, tests: list[str]) -> dict[str, str]:
    """Return the entries of some tests as ``entries_at`` does, where each is in a module of its own."""
    sources = {f"test_{number}": f"{header.lstrip()}{test}" for number, test in enumerate(tests)}
    files = files | {f"tests/{name}.py": source for name, source in sources.items()}
    found = of_tests(convert_files(tmp_path, {name: dedent(text).lstrip() for name, text in files.items()}))
    assert not [entry for entry in found.entries if "nothing shows" in entry.message]
    return {line: code for name, source in sources.items() for line, code in entries_at(found, name, source).items()}


PATCHES = """
import functools
import json
from unittest import mock
from unittest.mock import AsyncMock, MagicMock, Mock, create_autospec, patch
import pytest
from pytest_mock import MockerFixture
from app import services
from app.services import Gateway, gateway
from kwik.crud import crud_users
PATH = "app.services"
NAME = "add_book"
class Fake(Gateway):
    def send(self, context): return 1
class Other:
    async def send(self, context): return 1
class Worse:
    def send(self, context): return 1
class Worst(Worse): ...
class Maker:
    def make(self, value): return MagicMock(return_value=value)
def give(): return 1
def make_mock(value): return MagicMock(return_value=value)
@pytest.fixture
def factory(): return make_mock
async def give_book(): yield 1
async def give_async(): return 1
"""


@pytest.mark.parametrize(
    ("patches", "code"),
    [
        # What patch makes itself, for a coroutine, a function that stays sync, and what is no function.
        (
            """
            patch("app.services.add_book")
            patch(f"{PATH}.{NAME}", side_effect=give)
            patch.object(services, "add_book", autospec=True)
            patch.object(Gateway, "send", spec=True)
            patch("kwik.crud.crud_users.get")
            patch("kwik.security.get_password_hash")
            patch("app.services.get_password_hash")
            patch("app.services.logger")
            patch("app.services.logger.info")
            patch("app.services.http.get", return_value=1)
            patch("app.services.kwik_logger")
            patch("app.services.kwik_logger.info")
            patch("kwik.logging.logger.info")
            patch("kwik.database.logger")
            patch("kwik.database.logger.warning")
            patch("app.sending.logger.info")
            patch("app.sending.kwik_logger.info")
            patch("app.sending.http.get", return_value=1)
            patch("app.sending.send.delay")
            patch("app.sending.send.apply_async")
            patch("app.models.Book.title", "a")
            patch("app.services.open", mock.mock_open())
            patch("app.services.print")
            patch("app.services.new", create=True)
            monkeypatch.setattr(services, "new", give, raising=False)
            patch("app.services.LIMIT", 4)
            patch("app.services.one")
            patch("app.services.plain")
            patch("app.services.already", MagicMock(return_value=give_async()))
            patch("app.services.already", give)
            patch("app.services.already.__doc__", "a")
            patch.object(services.already, unknown, "a")
            patch("json.dumps")
            patch.object(json, "dumps", lambda _: "x")
            patch.object(json, NAME, lambda _: "x")
            patch.object(json, unknown, lambda _: "x")
            patch.object(services.plain, unknown, lambda _: "x")
            patch.object(unknown, "other", lambda _: "x")
            patch.object(services.plain, "name", lambda: "x")
            patch.object(services.gateway, "nothing")
            patch.multiple(json, dumps=mock.DEFAULT)
            patch.dict("app.services.HANDLERS", {"a": give})
            monkeypatch.setitem(services.HANDLERS, "a", lambda: 1)
            """,
            None,
        ),
        # What gives a coroutine by itself.
        (
            """
            patch("app.services.add_book", AsyncMock(return_value=1))
            patch("app.services.add_book", new_callable=AsyncMock)
            patch("app.services.load", new_callable=AsyncMock, return_value=1)
            patch.object(services, "add_book", create_autospec(crud_users.get))
            monkeypatch.setattr(services, "add_book", give_async)
            monkeypatch.setattr(services, "gateway", Other())
            monkeypatch.setattr(services, "gateway", create_autospec(gateway))
            monkeypatch.setattr(services, "gateway", MagicMock(spec=Gateway))
            patch("app.services.gateway", spec=True)
            patch("kwik.crud.users.burn_password_check_async", AsyncMock())
            patch("kwik.dependencies.session.async_session_scope", side_effect=give_async)
            patch("app.services.Gateway", autospec=True)
            patch("app.services.gateway", None)
            patch("app.services.Gateway", return_value=Other())
            patch("app.services.Gateway", return_value=gateway)
            patch("app.services.Gateway", return_value=MagicMock(spec=Gateway))
            patch("app.services.Gateway", return_value=None)
            patch("app.services.Gateway", spec=True, return_value=MagicMock())
            patch("app.services.Gateway", spec_set=True, return_value=Worse())
            patch("app.services.Gateway", MagicMock(return_value=Other()))
            monkeypatch.setattr(services, "Gateway", MagicMock(return_value=MagicMock(spec=Gateway)))
            one = MagicMock(return_value=MagicMock(spec=Gateway)); monkeypatch.setattr(services, "Gateway", one)
            two = MagicMock(); two.return_value = Other(); monkeypatch.setattr(services, "Gateway", two)
            three = MagicMock(); three.return_value.send = AsyncMock(); patch("app.services.Gateway", three)
            patch("app.services.Gateway", side_effect=ValueError)
            patch("app.services.Gateway", MagicMock(side_effect=ValueError("a")))
            four = MagicMock(); four.side_effect = ValueError; monkeypatch.setattr(services, "Gateway", four)
            monkeypatch.setattr(services, "add_book", lambda context: crud_users.get(entity_id=1, context=context))
            patch("app.services.add_book", lambda context: services.gateway.send(context))
            services.add_book = lambda context: crud_users.get(entity_id=1, context=context)
            services.already = lambda: services.hashed_later()
            patch.object(Gateway, "send", lambda self, context: services.add_book(context))
            monkeypatch.setattr(services, "add_book", client.post)
            monkeypatch.setattr(services, "add_book", functools.partial(client.get, "/"))
            patch("app.services.add_book", functools.partial(services.hashed_later))
            services.add_book = getattr(client, "get")
            monkeypatch.setattr(client, "get", client.post)
            monkeypatch.setattr(session, "commit", session.flush)
            """,
            None,
        ),
        # What it uses in another way has to be awaited: one that is ``async def`` is right in both places.
        (
            """
            monkeypatch.setattr(services, "add_book", lambda context: crud_users.get(entity_id=1, context=context).id)
            services.add_book = lambda context: [crud_users.get(entity_id=1, context=context)]
            patch("app.services.add_book", lambda context: crud_users.get(entity_id=services.already(), context=1))
            """,
            "CV030",
        ),
        # What does not.
        (
            """
            monkeypatch.setattr(services, "add_book", lambda _: 1)
            monkeypatch.setattr(services, "add_book", lambda context: unknown.load(context))
            monkeypatch.setattr(session, "commit", lambda: None)
            monkeypatch.setattr("app.services.add_book", give)
            monkeypatch.setattr(target=services, name="add_book", value=give, raising=False)
            patch.object(services, "add_book", new=give)
            mocker.patch("app.services.add_book", give)
            other.patch.object(gateway, "send", give)
            unknown.setattr(services, "add_book", give)
            services.add_book = give
            monkeypatch.setattr(services, "add_book", make_mock("h"))
            patch("app.services.add_book", make_mock("h"))
            patch.object(services, "add_book", new=Maker().make("h"))
            services.add_book = factory("h")
            """,
            "CV051",
        ),
        # Objects with coroutines, whose mock has none.
        (
            """
            patch("app.services.gateway")
            patch("app.services.Gateway")
            patch("app.services.gateway", MagicMock())
            patch("app.services.gateway", unknown)
            monkeypatch.setattr(services, "gateway", Worse())
            monkeypatch.setattr(services, "gateway", json.JSONDecoder())
            monkeypatch.setattr(services, "Gateway", Worst)
            patch("app.services.gateway", return_value=MagicMock())
            patch("app.services.Gateway", return_value=MagicMock())
            patch("app.services.Gateway", return_value=unknown)
            patch("app.services.Gateway", autospec=True, return_value=MagicMock())
            patch("app.services.gateway", MagicMock(return_value=Other()))
            patch("app.services.Gateway", MagicMock(return_value=MagicMock()))
            monkeypatch.setattr(services, "Gateway", Mock(return_value=json.JSONDecoder()))
            monkeypatch.setattr(services, "Gateway", MagicMock(spec=Gateway))
            one = MagicMock(return_value=MagicMock()); monkeypatch.setattr(services, "Gateway", one)
            two = MagicMock(); two.return_value.send.return_value = 1; patch("app.services.Gateway", two)
            three = Mock(spec=Gateway); three.return_value.send.return_value = 1; patch("app.services.Gateway", three)
            four = MagicMock(); four.return_value = Worse(); monkeypatch.setattr(services, "Gateway", four)
            patch("app.services.Gateway", side_effect=[1])
            patch("app.services.gateway", side_effect=ValueError)
            patch("app.services.Gateway", MagicMock(side_effect=give))
            five = patch("app.services.Gateway").start(); five.side_effect = ValueError
            six = Mock(); six.return_value.name.side_effect = ValueError; patch("app.services.Gateway", six)
            seven = Mock(); seven.name.side_effect = ValueError; patch("app.services.Gateway", seven)
            """,
            "CV050",
        ),
        # What cannot be read, or is not what it was.
        (
            """
            patch("app.services.nothing")
            patch("app.nowhere.add_book")
            patch(unknown)
            patch("app.services.class")
            patch("app.services.a b")
            patch("kwik.crud.users.get_password_hash")
            patch("app.services.create_session")
            patch("kwik.database.create_session")
            patch("app.services.unnamed")
            patch("app.services.get_book")
            patch("app.services.get_book", give_book)
            patch(PATH + ".add_book")
            patch(f"{services.__name__}.add_book")
            patch.multiple("app.services", add_book=mock.DEFAULT, one=give)
            patch.multiple(Gateway, send=give)
            patch.object(services, unknown)
            patch.object(unknown, "add_book")
            patch.object(services, "add_book", unknown)
            patch.object(services, "add_book", new_callable=unknown)
            patch.object(services, "add_book", spec=give_async)
            patch.object(services, "load", autospec=True)
            patch.object(services, "load", wraps=give)
            """,
            "CV050",
        ),
    ],
)
def test_patches(tmp_path: Path, patches: str, code: str | None) -> None:
    """Each is reported once when what takes the place of something does not do what it has to, or may not."""
    lines = dedent(patches).strip().splitlines()
    body = "".join(f"    {line}\n" for line in lines)
    names = "monkeypatch, mocker, client, session, unknown, factory, other: MockerFixture"
    source = f"{PATCHES.lstrip()}def test_a({names}):\n{body}"
    found = converted(tmp_path, test_a=source)
    assert entries_at(found, "test_a", source) == ({} if code is None else dict.fromkeys(lines, code))
    assert found.files["tests/test_a.py"].endswith(body)


BOUND = """
from functools import partial
from app.services import Gateway, add_book, already, gateway, one
from kwik.crud import crud_users
add = partial(add_book, None)
again = partial(add)
send = partial(gateway.send, context=None)
find = partial(crud_users.get, context=None)
was = partial(already)
itself = partial(itself, 1)
plain = partial(one)
make = partial(Gateway)
other = partial(unknown, 1)
"""


@pytest.mark.parametrize(
    ("patches", "code"),
    [
        (
            """
            monkeypatch.setattr(bound, "add", lambda: 1)
            monkeypatch.setattr("app.bound.add", give)
            patch("app.bound.again", lambda: 1)
            patch.object(bound, "send", give)
            patch.object(bound, "find", lambda entity_id: 1)
            bound.add = give
            """,
            "CV051",
        ),
        (
            """
            patch("app.bound.add")
            patch("app.bound.add", side_effect=give)
            monkeypatch.setattr(bound, "add", give_async)
            monkeypatch.setattr(bound, "add", AsyncMock(return_value=1))
            monkeypatch.setattr(bound, "add", functools.partial(give_async))
            monkeypatch.setattr(bound, "add", lambda: crud_users.get(entity_id=1, context=None))
            monkeypatch.setattr(bound, "was", lambda: 1)
            monkeypatch.setattr(bound, "plain", lambda: 1)
            monkeypatch.setattr(bound, "make", lambda: 1)
            monkeypatch.setattr(bound, "make", MagicMock())
            monkeypatch.setattr(bound, "other", lambda: 1)
            monkeypatch.setattr(bound, "itself", lambda: 1)
            monkeypatch.setattr(services, "add_book", bound.add)
            """,
            None,
        ),
    ],
)
def test_what_takes_the_place_of_a_partial(tmp_path: Path, patches: str, code: str | None) -> None:
    """It gives what the function gives that it calls, so it needs what that one needs in its place."""
    lines = dedent(patches).strip().splitlines()
    source = f"{PATCHES.lstrip()}from app import bound\ndef test_a(monkeypatch):\n"
    source += "".join(f"    {line}\n" for line in lines)
    files = APP | {"src/app/bound.py": BOUND, "tests/test_a.py": source}
    found = of_tests(convert_files(tmp_path, {name: dedent(text).lstrip() for name, text in files.items()}))
    assert entries_at(found, "test_a", source) == ({} if code is None else dict.fromkeys(lines, code))


CHECK_IMPORT = "check that it does: then "
IMPORT_OF = "is an import of `{}`, and the API table does not say whether that module still has it in 2.0"
USES = "in 2.0 the async code of kwik uses `{}` in its place, so that module may not have it any more"


@pytest.mark.parametrize(
    ("path", "says", "fix"),
    [
        (
            "kwik.applications.kwik.build_api_router",
            IMPORT_OF.format("kwik.api.api.build_api_router"),
            f"{CHECK_IMPORT}the patch is right as it is",
        ),
        (
            "kwik.testing.fixtures.factories.crud_roles",
            IMPORT_OF.format("kwik.crud.roles.crud_roles"),
            f"{CHECK_IMPORT}give it its class as `spec`, for the methods that are coroutines",
        ),
        (
            "kwik.testing.fixtures.factories.Scenario",
            IMPORT_OF.format("kwik.testing.scenario.Scenario"),
            f"{CHECK_IMPORT}give it its class as `spec`, for the methods that are coroutines",
        ),
        (
            "kwik.testing.client.open_session",
            IMPORT_OF.format("kwik.auth.service.open_session"),
            f"{CHECK_IMPORT}give it an `AsyncMock`, since it is a coroutine function",
        ),
        (
            "kwik.testing.scenario.crud_users.get",
            IMPORT_OF.format("kwik.crud.users.crud_users.get"),
            f"{CHECK_IMPORT}give it an `AsyncMock`, since it is a coroutine function",
        ),
        (
            "kwik.dependencies.session.session_scope",
            USES.format("kwik.database.async_session_scope"),
            "patch `kwik.dependencies.session.async_session_scope` when it is there, with something async in its place",
        ),
        (
            "kwik.crud.users.burn_password_check",
            USES.format("kwik.security.burn_password_check_async"),
            "patch `kwik.crud.users.burn_password_check_async` when it is there, with something async in its place",
        ),
        ("kwik.applications.run.uvicorn.run", "is not in the API table of kwik", "check in kwik 2.0 that the module"),
        ("kwik.applications.kwik.pformat", "is not in the API table of kwik", "check in kwik 2.0 that the module"),
        ("kwik.crud.autocrud._sort_query", "is `kwik.crud.sort_query` in 2.0", "look up in kwik 2.0"),
    ],
)
def test_names_that_a_module_of_kwik_imports(tmp_path: Path, path: str, says: str, fix: str) -> None:
    """The table has a name where it is defined: whether another module still imports it is to be checked."""
    uses = "    with session_scope(session=create_session(engine)) as one: one.flush()\n"
    source = (
        "from unittest.mock import patch\nfrom kwik.database import create_session, session_scope\n"
        f"def test_a():\n    with patch('{path}'): ...\ndef test_b(kwik_schema, engine):\n{uses}"
    )
    [entry] = converted(tmp_path, test_a=source).entries
    assert (entry.code, entry.severity) == ("CV050", "review")
    assert entry.message.startswith(f"`{path}`")
    assert says in entry.message
    assert (entry.fix or "").startswith(fix)
    assert "spec=True" not in (entry.fix or "")


@pytest.mark.parametrize(
    ("patched", "path"),
    [
        ("patch.object(users, 'burn_password_check')", "kwik.crud.users.burn_password_check"),
        ("monkeypatch.setattr(deps, 'session_scope', unknown)", "kwik.dependencies.session.session_scope"),
        ("patch.object(kwik.dependencies.session, 'session_scope')", "kwik.dependencies.session.session_scope"),
        ("patch.object(factories.crud_roles, 'get')", "kwik.testing.fixtures.factories.crud_roles.get"),
        ("patch.object(deps, 'logger')", None),
        ("patch.object(deps, '_get_session')", None),
        ("patch.object(crud_users, 'nothing')", None),
    ],
)
def test_the_name_of_a_module_of_kwik_that_a_test_imports(tmp_path: Path, patched: str, path: str | None) -> None:
    """It has the entry that its path has."""
    header = (
        "from unittest.mock import patch\nimport kwik.dependencies.session\nfrom kwik.crud import crud_users, users\n"
        "from kwik.dependencies import session as deps\nfrom kwik.testing.fixtures import factories\n"
    )
    ways = [patched, *([f"patch('{path}')"] if path is not None else [])]
    found = [
        converted(tmp_path / str(place), test_a=f"{header}def test_a(monkeypatch, unknown):\n    {way}\n").entries
        for place, way in enumerate(ways)
    ]
    says = [[(entry.code, entry.message, entry.fix) for entry in one] for one in found]
    assert all(one == says[0] for one in says)
    assert [code for code, *_ in says[0]] == ([] if path is None else ["CV050"])


def test_a_function_of_a_fixture_in_the_place_of_something(tmp_path: Path) -> None:
    """The finding for the function where it is not followed says what to do: a patch has none beside it."""
    lines = """
        monkeypatch.setattr(services, "one", make)
        monkeypatch.setattr(services, unknown, make)
        monkeypatch.setattr("app.services.nothing", make)
        patch("app.services.gateway", side_effect=make)
        patch("app.services.gateway", SimpleNamespace(send=make))
        patch("app.services.gateway", Mock(other=make))
        services.gateway = Mock(other=make)
        services.add_book = user_factory
    """
    calls, given = dedent(lines).strip().splitlines(), "monkeypatch, make, user_factory, unknown"
    tests = "".join(f"def test_{number}({given}): {line}\n" for number, line in enumerate(calls))
    source = f"""{PATCHES.lstrip()}from types import SimpleNamespace
@pytest.fixture
def make(admin_context):
    def _make(*_): return crud_users.get(entity_id=1, context=admin_context)
    return _make
{tests}"""
    assert [*entries_at(converted(tmp_path, test_a=source), "test_a", source).values()] == ["CV011"] * len(calls)


def test_a_lambda_that_calls_what_a_fixture_gives(tmp_path: Path) -> None:
    """The function of the fixture is a coroutine function in 2.0, and so the lambda may take the place of one."""
    source = (
        "import pytest\nfrom app import services\n@pytest.fixture\ndef make(admin_context):\n"
        "    def _make(): return services.add_book(admin_context)\n    return _make\n"
        "def test_a(make, monkeypatch):\n"
        "    monkeypatch.setattr(services, 'send_book', lambda: make(), raising=False)\n"
        "    monkeypatch.setattr(services, 'hashed_later', lambda: make())\n"
        "    monkeypatch.setattr(services, 'one', lambda: make())\n"
    )
    found = entries_at(converted(tmp_path, test_a=source), "test_a", source)
    in_place_of_none = [line for line in source.splitlines() if "'send_book'" in line or "'one'" in line]
    assert found == {line.strip(): "CV030" for line in in_place_of_none}


def test_a_fake_for_a_method_of_a_class(tmp_path: Path) -> None:
    """A mock on a class does not get the object, so the fake itself has to be a coroutine function."""
    source = """
        from app import services
        from app.services import Gateway
        def test_a(monkeypatch):
            monkeypatch.setattr(Gateway, "send", lambda self, context: 1)
            monkeypatch.setattr("app.services.Gateway.send", lambda self, context: 1)
            monkeypatch.setattr(services.gateway, "send", lambda context: 1)
    """
    fixes = [entry.fix or "" for entry in converted(tmp_path, test_a=source).entries]
    assert ["`AsyncMock" in fix for fix in fixes] == [False, False, True]
    assert ["`async def` in its place" in fix for fix in fixes] == [True, True, False]


LINES = """
from fastapi.responses import StreamingResponse
from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession
async def lines(session: AsyncSession):
    for number in await session.scalars(select(1)):
        yield number
async def load(session: AsyncSession): return [one async for one in lines(session)]
async def streamed(session: AsyncSession):
    for number in await session.scalars(select(1)):
        yield number
def stream(session: AsyncSession): return StreamingResponse(streamed(session))
"""


@pytest.mark.parametrize(
    ("fake", "name", "is_wrong"),
    [
        ("def fake(session): yield 1", "lines", True),
        ("async def fake(session): yield 1", "lines", False),
        ("def fake(session): yield 1", "streamed", False),
    ],
)
def test_a_fake_for_an_async_generator(tmp_path: Path, fake: str, name: str, is_wrong: bool) -> None:  # noqa: FBT001
    """No ``async for`` reads a plain one; ``StreamingResponse`` reads both."""
    change = f'monkeypatch.setattr(report, "{name}", fake)'
    source = f"from app import report\nasync def test_a(monkeypatch):\n    {fake}\n    {change}\n"
    files = APP | {"src/app/report.py": LINES.lstrip(), "tests/test_a.py": source}
    found = convert_files(tmp_path, files)
    entries = [entry for entry in found.entries if entry.path.name == "test_a.py"]
    assert [(entry.code, entry.severity) for entry in entries] == [("CV051", "edit")] * is_wrong
    if is_wrong:
        [entry] = entries
        assert entry.message == "`report.lines` is an async generator in 2.0, and `fake` takes its place, a plain one"
        assert entry.fix == "make it an `async def` with the same `yield`"


STOCK = """
from app.crud import crud_books
class Table:
    @staticmethod
    def count(context): return crud_books.get(entity_id=1, context=context)
class Stock(Table):
    @classmethod
    def load(cls, context): return crud_books.get(entity_id=2, context=context)
    def send(self, context): return crud_books.get(entity_id=3, context=context)
"""


@pytest.mark.parametrize(
    ("patches", "fix"),
    [
        ("one = MagicMock(); monkeypatch.setattr(stock, 'Table', one)", "give the mock the class"),
        ("monkeypatch.setattr(stock, 'Table', MagicMock())", "give the mock the class"),
        ("monkeypatch.setattr(stock, 'Table', MagicMock(side_effect=ValueError))", "give the mock the class"),
        ("patch('app.stock.Table', side_effect=ValueError)", "pass `spec=True`"),
        ("monkeypatch.setattr(stock, 'Table', MagicMock(spec=stock.Table))", None),
        ("one = MagicMock(); one.count = AsyncMock(); monkeypatch.setattr(stock, 'Table', one)", None),
        # The objects of the other one have a coroutine too.
        ("monkeypatch.setattr(stock, 'Stock', MagicMock())", "set its `return_value`"),
        ("monkeypatch.setattr(stock, 'Stock', MagicMock(spec=stock.Stock))", "set its `return_value`"),
        ("one = MagicMock(); one.return_value.send = AsyncMock(); patch('app.stock.Stock', one)", "give the mock the"),
    ],
)
def test_the_static_methods_of_a_patched_class(tmp_path: Path, patches: str, fix: str | None) -> None:
    """They are called on the class, so its mock has to have them itself, and gets them from its ``spec``."""
    source = (
        "from unittest.mock import AsyncMock, MagicMock, patch\nfrom app import stock\n"
        f"def test_a(monkeypatch):\n    {patches}\n"
    )
    files = {name: dedent(text).lstrip() for name, text in (APP | {"src/app/stock.py": STOCK}).items()}
    found = of_tests(convert_files(tmp_path, files | {"tests/test_a.py": source}))
    assert entries_at(found, "test_a", source) == ({} if fix is None else {patches: "CV050"})
    assert all((entry.fix or "").startswith(fix or "") for entry in found.entries)


OF_A_RESULT = "set `shelf.first.return_value = MagicMock()` first"
"""What the advice to give a ``spec`` says of the results of coroutines."""


def test_what_a_patched_class_gives(tmp_path: Path) -> None:
    """Its ``return_value`` takes the place of the objects, so the advice is about that."""
    source = """
        from unittest.mock import MagicMock, patch
        class Fake:
            def send(self, context): return 1
        class FakeScenario:
            def build(self): return 1
        def test_a():
            patch("app.services.Gateway")
            patch("app.services.gateway", return_value=MagicMock())
            patch("app.services.Gateway", return_value=MagicMock())
            patch("app.services.Gateway", return_value=Fake())
            patch("app.services.Gateway", MagicMock(return_value=MagicMock()))
            patch("kwik.testing.Scenario", return_value=FakeScenario())
            made = MagicMock(return_value=MagicMock())
            patch("app.services.Gateway", made)
    """
    found = converted(tmp_path, test_a=source).entries
    assert [entry.message.replace(" has coroutines in 2.0", "") for entry in found] == [
        "`app.services.Gateway` (`send`), and the mock in its place has none",
        "`app.services.gateway` (`send`), and the mock in its place has none",
        "`app.services.Gateway()`, and the mock in its place has none for `send`",
        "`app.services.Gateway()`, and the `Fake` in its place has a plain function for `send`",
        "`app.services.Gateway()`, and the mock in its place has none for `send`",
        "`kwik.testing.Scenario()`, and the `FakeScenario` in its place has a plain function for `build`",
        "`app.services.Gateway`, and the mock in its place has none for `send`",
    ]
    fixes = [entry.fix or "" for entry in found]
    assert [fix.partition("`")[0] for fix in fixes] == [
        *("pass ", "pass ", "give the mock the class whose place it takes as "),
        *("make it an ", "give the mock the class whose place it takes as ", "make it an ", "set its "),
    ]
    assert [OF_A_RESULT in fix for fix in fixes] == [True, True, True, False, True, False, True]
    assert ["What the test gives a class as its `return_value` needs them itself" in fix for fix in fixes] == [
        *(True, True),
        *[False] * 5,
    ]


MOCKS_BEFORE = """
import mock as other
from unittest import mock
from unittest.mock import MagicMock, Mock, patch
from app import services
def test_a(monkeypatch, mocker):
    monkeypatch.setattr(services, "add_book", MagicMock(return_value=1))
    monkeypatch.setattr(services, "one", MagicMock(return_value=1))
    patch.object(services, "add_book", mock.Mock())
    patch.object(services, "add_book", new_callable=other.MagicMock)
    mocker.patch("app.services.add_book", mocker.MagicMock())
    with monkeypatch.context() as inner:
        inner.setattr(services, "add_book", Mock(name="add"))
def test_b(monkeypatch):
    add = MagicMock()
    add.return_value = 1
    monkeypatch.setattr(services, "add_book", add)
    monkeypatch.setattr("app.crud.crud_books.create", add)
    assert add.call_count == 0
def test_c(monkeypatch):
    add = MagicMock()
    monkeypatch.setattr(services, "add_book", add)
    add(1)
@patch("app.services.load")
def test_d(load, mocker):
    with patch.object(services, "load", return_value=1), mocker.patch(
        "app.services.load",
        spec=True,
    ): ...
"""
MOCKS_AFTER = """
from unittest.mock import AsyncMock
from unittest import mock
from unittest.mock import MagicMock, patch
from app import services
def test_a(monkeypatch, mocker):
    monkeypatch.setattr(services, "add_book", AsyncMock(return_value=1))
    monkeypatch.setattr(services, "one", MagicMock(return_value=1))
    patch.object(services, "add_book", mock.AsyncMock())
    patch.object(services, "add_book", new_callable=AsyncMock)
    mocker.patch("app.services.add_book", mocker.AsyncMock())
    with monkeypatch.context() as inner:
        inner.setattr(services, "add_book", AsyncMock(name="add"))
def test_b(monkeypatch):
    add = MagicMock()
    add.return_value = 1
    monkeypatch.setattr(services, "add_book", add)
    monkeypatch.setattr("app.crud.crud_books.create", add)
    assert add.call_count == 0
def test_c(monkeypatch):
    add = MagicMock()
    monkeypatch.setattr(services, "add_book", add)
    add(1)
@patch("app.services.load", new_callable=AsyncMock)
def test_d(load, mocker):
    with patch.object(services, "load", return_value=1, new_callable=AsyncMock), mocker.patch(
        "app.services.load",
        spec=True,
        new_callable=AsyncMock,
    ): ...
"""


def test_plain_mocks_become_async_ones(tmp_path: Path) -> None:
    """
    One in a variable stays and is reported, whatever else the test does with it.

    Under a decorator that stays a plain function, ``patch`` has to be told that it replaces a coroutine function.
    """
    found = converted(tmp_path, test_a=MOCKS_BEFORE)
    assert sorted(found.files["tests/test_a.py"].splitlines()) == sorted(MOCKS_AFTER.lstrip().splitlines())
    lines = MOCKS_BEFORE.lstrip().splitlines()
    assert [(entry.code, lines[entry.line - 1].strip()) for entry in found.entries] == [
        ("CV051", 'monkeypatch.setattr(services, "add_book", add)'),
        ("CV051", 'monkeypatch.setattr("app.crud.crud_books.create", add)'),
        ("CV051", 'monkeypatch.setattr(services, "add_book", add)'),
    ]


SHELVES = """
from dataclasses import dataclass
from kwik.crud import Context
from sqlalchemy.orm import Session
from app.crud import crud_books
class Repo:
    def count(self, session: Session): return session.scalar(1)
    def name(self): return "repo"
class Service:
    def __init__(self, session: Session, name="a"):
        self.session = session or None
        self.name = name
        self.context = Context(session=session, user=None)
    def save(self, one):
        self.session.add(one)
        self.session.flush()
    def load(self): return crud_books.get(entity_id=1, context=self.context)
class Special(Service):
    def __init__(self, number, session: Session):
        super().__init__(session)
        self.number: int = number
class Annotated:
    def __init__(self, repo: Repo): self.repo: Repo = repo
    def count(self): return self.repo.count(None)
@dataclass
class Box:
    number: int
    repo: Repo
    def count(self): return self.repo.count(None)
class Named:
    def __init__(self, repo: Repo): self.repo = repo
    def name(self): return self.repo.name()
class Holder:
    def __init__(self, repo: Repo): self.box = Box(1, repo)
@dataclass
class Pair:
    one: Repo
    other: Repo
def both(pair: Pair): return pair.one.count(None) + pair.other.count(None)
def report(repo: Repo, session: Session): return repo.count(session)
def through(session: Session): return report(Repo(), session)
def total(ctx: Context): return ctx.session.scalar(1)
def add(ctx): return crud_books.create(obj_in=1, context=ctx)
def named(repo: Repo): return repo.name()
def circle(repo: Repo, number=1): return circle(repo, 0) if number else repo.count(None)
shared = Repo()
"""
DOUBLES = """
from types import SimpleNamespace
from unittest.mock import AsyncMock, MagicMock, Mock, create_autospec, patch
import pytest
from kwik.crud import Context
from sqlalchemy.exc import NoResultFound
from sqlalchemy.ext.asyncio import AsyncSession
from sqlalchemy.orm import Session
from app import shelves
from app.crud import crud_books
from app.shelves import Annotated, Box, Named, Repo, Service, Special, add, circle, named, report, through, total
from vendor import SendError
from vendor.exceptions import handle
class Fake:
    def count(self, session): return 1
class Right:
    async def count(self, session): return 1
    def name(self): return "right"
class Own(Repo):
    def count(self, session): return 1
class FakeSession:
    def add(self, one): ...
    def flush(self): ...
    def scalar(self, statement): return 1
class FakeContext:
    session = MagicMock()
class Mine:
    def __init__(self): self.repo = Repo()
class Missing(LookupError): ...
def make_repo(): return MagicMock()
def context_of(session, user=None): return SimpleNamespace(session=session, user=user)
async def give(*_): return 1
@pytest.fixture
def repo(): return Mock()
@pytest.fixture
def with_flush():
    mock = MagicMock()
    mock.flush = AsyncMock()
    return mock
@pytest.fixture
def right():
    mock = MagicMock(spec=Repo)
    yield mock
@pytest.fixture
def namespace(): return SimpleNamespace(session=Mock(), user=None)
"""


@pytest.mark.parametrize(
    ("given", "code"),
    [
        (
            """
            report(MagicMock(), session)
            report(session=session, repo=Mock())
            report(mocker.MagicMock(), session)
            report(made, session)
            report(make_repo(), session)
            report(repo, session)
            report(Fake(), session)
            report(Repo(), MagicMock())
            report(MagicMock(spec=Session), session)
            shelves.report(MagicMock(), session)
            through(Mock())
            with patch("app.shelves.Repo.count"): report(MagicMock(), session)
            through(made.session)
            through(context.session)
            circle(Mock())
            Service(Mock()).save(1)
            Service(MagicMock(spec=Session), name="b")
            Service(create_autospec(Session, instance=True))
            Service(MagicMock(spec=["add", "flush"]))
            Service(FakeSession())
            made.count = AsyncMock(); Service(made)
            made.flush = Mock(); Service(made)
            made.flush = lambda: None; Service(made)
            made.flush.return_value = AsyncMock(); Service(made)
            other.flush = AsyncMock(); Service(made)
            Service(MagicMock(flush=Mock(), scalar=AsyncMock()))
            Special(1, Mock())
            Annotated(Mock())
            Box(1, Mock())
            Box(number=1, repo=Fake())
            total(MagicMock())
            total(FakeContext())
            total(Context(session=MagicMock(), user=None))
            total(Context(FakeSession(), None))
            total(SimpleNamespace(session=MagicMock(), user=None))
            total(SimpleNamespace(session=FakeSession()))
            total(namespace)
            total(context_of(MagicMock()))
            total(context_of(session=FakeSession(), user=1))
            held = context_of(made); total(held)
            add(MagicMock())
            shelf.repo = MagicMock()
            shelf.repo = Fake()
            shelves.shared = Mock()
            shelf.repo = Repo(); report(Repo(), Mock())
            made.count.side_effect = [1, ValueError]; report(made, session)
            number, one = 1, Mock(); report(one, session)
            (one, number), last = (Mock(), 1), Mock(spec=Repo); report(one, session)
            one, number = Mock(spec=Repo), 1; one, number = Mock(), 1; report(one, session)
            one, number = Mock(), 1; shelf.repo = one
            made.count.side_effect = give; report(made, session)
            made.count.side_effect = handle; report(made, session)
            made.flush.side_effect = ValueError; Service(made)
            made.session.flush.side_effect = ValueError; add(made)
            """,
            "CV050",
        ),
        (
            """
            report(MagicMock(spec=Repo), session)
            report(create_autospec(Repo, instance=True), session)
            report(AsyncMock(), session)
            report(Right(), session)
            report(Own(), session)
            report(right, session)
            report(MagicMock(spec=Repo), MagicMock())
            report(Repo(), session)
            report(unknown, session)
            Service(MagicMock(spec=AsyncSession))
            Service(session, name=MagicMock())
            Special(MagicMock(), session)
            Service(None)
            Box(MagicMock(), Repo())
            Named(MagicMock())
            made.count = AsyncMock(); report(made, session)
            made.count = give; report(made, session)
            made.session.scalar = AsyncMock(); total(made)
            made.session = AsyncMock(); total(made)
            made.session.create = made.flush = AsyncMock(); Service(made)
            report(MagicMock(count=AsyncMock()), session)
            Service(Mock(add=Mock(), flush=AsyncMock()))
            Service(with_flush)
            Box(1, MagicMock(count=give))
            total(MagicMock(session=AsyncMock()))
            total(Context(session=MagicMock(scalar=AsyncMock()), user=None))
            add(MagicMock(session=MagicMock(flush=AsyncMock())))
            named(MagicMock())
            named(Fake())
            total(Context(session=MagicMock(spec=AsyncSession), user=None))
            total(SimpleNamespace(session=MagicMock(spec=AsyncSession), user=None))
            total(SimpleNamespace(session=session, user=MagicMock()))
            total(SimpleNamespace(session=AsyncMock()))
            total(context_of(session, user=MagicMock()))
            total(context_of(MagicMock(spec=AsyncSession)))
            print(MagicMock())
            with patch.object(crud_books, "create"): add(MagicMock())
            with patch.object(crud_books, "create"): crud_books.create(obj_in=1, context=MagicMock())
            with patch("app.shelves.report"): through(MagicMock())
            with patch("app.shelves.Repo", autospec=True): through(MagicMock())
            shelf.repo = MagicMock(spec=Repo)
            shelf.repo = Right()
            shelf.repo = Repo()
            shelf.number = MagicMock()
            Mine().repo = Fake()
            made.count.side_effect = ValueError; report(made, session)
            number, one = Mock(), Mock(spec=Repo); report(one, session)
            one, number = Mock(), 1; one, number = Mock(spec=Repo), 1; report(one, session)
            made.count.side_effect = NoResultFound("a"); report(made, session)
            made.count.side_effect = Missing; report(made, session)
            made.count.side_effect = SendError("a"); report(made, session)
            made.session.scalar.side_effect = ValueError("a"); total(made)
            report(MagicMock(**{"count.side_effect": Missing()}), session)
            """,
            None,
        ),
    ],
)
def test_objects_that_are_given(tmp_path: Path, given: str, code: str | None) -> None:
    """A mock or a fake is reported where code gets it that awaits a method which gives no coroutine there."""
    lines = dedent(given).strip().splitlines()
    tests = [
        "def test_a(session, mocker, repo, right, unknown, with_flush, namespace):\n"
        "    made = Mock()\n    other = Mock()\n    context = Context(MagicMock(), None)\n"
        f"    shelf = Annotated(Repo())\n    {line}\n"
        for line in lines
    ]
    found = entries_apart(tmp_path, APP | {"src/app/shelves.py": SHELVES}, DOUBLES, tests)
    assert found == ({} if code is None else dict.fromkeys(lines, code))


MAKERS = """
from collections.abc import Callable
from sqlalchemy.orm import Session
def kept(make: Callable[[], Session]):
    session = make()
    session.add(1)
    return session.scalar(1)
def at_once(make: Callable[[], Session]): return make().scalar(1)
def count(session: Session): return session.scalar(1)
def handed_on(make: Callable[[], Session]): return count(make())
def through(make: Callable[[], Session], number=1): return kept(make)
def plain(make: Callable[[], Session]): return make().add(1)
class Store:
    def __init__(self, make: Callable[[], Session]): self.make: Callable[[], Session] = make
    def count(self):
        session = self.make()
        return session.scalar(1)
"""
OF_MAKERS = """
from unittest.mock import AsyncMock, MagicMock, Mock
import pytest
from sqlalchemy.ext.asyncio import AsyncSession
from sqlalchemy.orm import Session
from app.makers import Store, at_once, handed_on, kept, plain, through
class FakeSession:
    def add(self, one): ...
    def scalar(self, statement): return 1
async def give(*_): return 1
def outer(): return MagicMock()
"""


@pytest.mark.parametrize(
    ("given", "text"),
    [
        (
            """
            kept(lambda: made)
            kept(lambda: MagicMock(spec=Session))
            kept(lambda: FakeSession())
            kept(MagicMock(return_value=made))
            kept(MagicMock(return_value=MagicMock(spec=Session)))
            kept(inner)
            kept(outer)
            at_once(lambda: made)
            handed_on(lambda: made)
            through(lambda: made)
            Store(lambda: made).count()
            """,
            "`make()` has",
        ),
        (
            """
            kept(MagicMock())
            made.return_value = Mock(); kept(made)
            """,
            "`make` has",
        ),
        (
            """
            kept(lambda: MagicMock(spec=AsyncSession))
            kept(lambda: session)
            kept(lambda: right)
            kept(MagicMock(return_value=AsyncMock()))
            kept(MagicMock(return_value=right))
            kept(MagicMock(return_value=session))
            kept(MagicMock(side_effect=ValueError))
            made.return_value = right; kept(made)
            kept(unknown)
            made.scalar = AsyncMock(); kept(lambda: made)
            plain(lambda: made)
            plain(MagicMock())
            plain(inner)
            """,
            "",
        ),
    ],
)
def test_a_mock_behind_a_function(tmp_path: Path, given: str, text: str) -> None:
    """What a call of the function gives is the session, so the mock that it gives needs the coroutines."""
    lines = dedent(given).strip().splitlines()
    tests = [
        "def test_a(session, unknown):\n    made = Mock()\n    right = MagicMock(spec=AsyncSession)\n"
        f"    def inner(): return made\n    {line}\n"
        for line in lines
    ]
    sources = {f"tests/test_{number:02}.py": f"{OF_MAKERS.lstrip()}{test}" for number, test in enumerate(tests)}
    found = convert_files(tmp_path, APP | {"src/app/makers.py": MAKERS.lstrip()} | sources)
    said = [entry for entry in found.entries if entry.code == "CV050"]
    assert [entry.path.name for entry in said] == (
        [f"test_{number:02}.py" for number in range(len(lines))] if text else []
    )
    assert all(text in entry.message for entry in said)


def with_shelves(tmp_path: Path, **tests: str) -> Project:
    """Convert the application with its shelves and modules of tests."""
    files = APP | {"src/app/shelves.py": SHELVES} | {f"tests/{name}.py": text for name, text in tests.items()}
    return convert_files(tmp_path, {name: dedent(text).lstrip() for name, text in files.items()})


def test_an_object_that_is_given_twice(tmp_path: Path) -> None:
    """
    There is one entry for a mock, where a test gives it first, also when tests of several modules do.

    There is one for a class, too, whatever makes its objects.
    """
    conftest = """
        import pytest
        from unittest.mock import AsyncMock, Mock, patch
        pytest_plugins = ("kwik.testing.fixtures",)
        @pytest.fixture
        def repo(): return Mock()
        @pytest.fixture
        def ready():
            mock = Mock()
            mock.count = AsyncMock()
            return mock
        @pytest.fixture
        def count():
            with patch("app.shelves.report") as mock: yield mock
    """
    first = """
        from unittest.mock import AsyncMock, Mock
        from app.shelves import Box, circle, report, through
        class Fake:
            def count(self, session): return 1
        def test_own(repo):
            repo.count = AsyncMock()
            report(repo, 0)
        def test_a(repo):
            report(repo, None)
            report(repo, 1)
            circle(repo)
        def test_b(repo): report(repo, 2)
        def test_c(count): through(Mock())
        def test_d(): report(Fake(), 3)
        def test_e(): report(Fake(), 4)
        def test_f(): Box(1, Fake()).count()
    """
    second = """
        from unittest.mock import Mock
        from app.shelves import report, through
        def test_c(repo): report(repo, 4)
        def test_d(repo): report(Mock(), 5)
        def test_e(ready): report(ready, 6)
        def test_f(count): through(Mock())
    """
    found = with_shelves(tmp_path, conftest=conftest, test_a=first, test_b=second)
    assert entries_at(found, "test_a", first) == {
        "report(repo, None)": "CV050",
        "def test_d(): report(Fake(), 3)": "CV050",
    }
    assert entries_at(found, "test_b", second) == {"def test_d(repo): report(Mock(), 5)": "CV050"}


def test_what_awaits_an_object(tmp_path: Path) -> None:
    """The message names the method that awaits it, since a test may use only the others."""
    source = """
        from unittest.mock import Mock
        from app.shelves import Holder, Pair, Special, add, both, through
        class Fake:
            def count(self, session): return 1
        def test_a():
            Special(1, Mock()).save(1)
            through(Mock())
            add(Mock())
            Holder(Mock())
            both(Pair(Fake(), Mock()))
    """
    found = with_shelves(tmp_path, test_a=source)
    load, save = "`app.shelves.Service.load`", "`app.shelves.Service.save`"
    of_service = [f"{load} awaits methods of `session`", f"{save} awaits `session.flush`"]
    entries = [entry for entry in found.entries if entry.code == "CV050"]
    assert [entry.message.partition(", and ")[0] for entry in entries] == [
        f"in 2.0 {', '.join(of_service)}",
        "in 2.0 `app.shelves.through` awaits `session.scalar`",
        "in 2.0 `app.shelves.add` awaits methods of `ctx.session`",
        "in 2.0 `app.shelves.Box.count` awaits `repo.count`",
        "in 2.0 `app.shelves.both` awaits `pair.one.count`",
        "in 2.0 `app.shelves.both` awaits `pair.other.count`",
    ]
    fixes = [entry.fix or "" for entry in entries]
    assert [OF_A_RESULT in fix for fix in fixes] == [True, True, False, True, False, True]
    of_crud = "`admin_context` when the class records who created a row, and `no_user_context` otherwise"
    assert [of_crud in fix for fix in fixes] == [True, False, True, False, False, False]


OVERRIDDEN = """
from dataclasses import dataclass
from typing import Annotated
from fastapi import APIRouter, Depends
from kwik.crud import Context
from kwik.database import create_engine, create_session
from kwik.dependencies import Session
from app.shelves import Repo
router = APIRouter()
class Notifier(Repo):
    def send(self, session: Session): return session.scalar(1)
    def name(self): return "notifier"
def get_notifier(): return Notifier()
def get_repo(): yield make()
def make() -> Repo: return Repo()
def get_number() -> int: return 1
def get_reader(): return create_session(create_engine(None))
def get_context() -> Context: ...
def get_other(name): return name
class Desk:
    def __init__(self, context: Context): self.context, self._name = context, "desk"
class Front:
    def __init__(self): self.by: Notifier = Notifier()
@dataclass
class Till:
    context: Context
class Clerk:
    def __init__(self, context: Context): self.context = context
    def name(self): return "clerk"
class Assistant(Clerk): ...
@dataclass
class Options:
    limit: int = 1
def get_desk() -> Desk: ...
def get_till() -> Till: ...
def get_front() -> Front: ...
def get_clerk() -> Clerk: ...
def get_assistant() -> Assistant: ...
def get_options() -> Options: ...
@router.get("/")
def index(session: Session, by: Annotated[Notifier, Depends(get_notifier)], repo: Annotated[Repo, Depends(get_repo)]):
    return by.send(session), repo.count(session)
"""
OVERRIDING = """
from unittest.mock import AsyncMock, MagicMock, patch
import pytest
from app.api import Notifier, get_context, get_notifier, get_number, get_other, get_reader, get_repo
from app.api import get_assistant, get_clerk, get_desk, get_front, get_options, get_till
from fastapi import FastAPI
class Fake:
    def send(self, session): return 1
    def count(self, session): return 1
class Right:
    async def send(self, session): return 1
    async def count(self, session): return 1
class Named:
    def name(self): return "named"
class Holder:
    def __init__(self): self.by, self.other = MagicMock(), Right()
app = FastAPI()
def fake(): return Fake()
def right(): return Right()
def mock(): return MagicMock()
def yields():
    one = Fake()
    yield one
"""


@pytest.mark.parametrize(
    ("overrides", "code"),
    [
        (
            """
            app.dependency_overrides[get_notifier] = Fake
            app.dependency_overrides[get_notifier] = fake
            app.dependency_overrides[get_notifier] = mock
            app.dependency_overrides[get_notifier] = yields
            app.dependency_overrides[get_notifier] = inner
            app.dependency_overrides[get_repo] = Fake
            app.dependency_overrides[Notifier] = Fake
            app.dependency_overrides = {get_notifier: Fake}
            app.dependency_overrides.update({get_notifier: Fake})
            app.dependency_overrides.setdefault(get_notifier, Fake)
            monkeypatch.setitem(app.dependency_overrides, get_notifier, Fake)
            patch.dict(app.dependency_overrides, {get_notifier: Fake})
            app.dependency_overrides[get_notifier] = lambda: given
            app.dependency_overrides[get_notifier] = lambda: holder.by
            app.dependency_overrides = {get_notifier: lambda: given, get_number: fake}
            app.dependency_overrides.update({get_notifier: lambda: given})
            monkeypatch.setitem(app.dependency_overrides, get_notifier, lambda: given)
            fakes = {get_notifier: lambda: given}; app.dependency_overrides.update(fakes)
            app.dependency_overrides[get_notifier] = lambda: Fake()
            app.dependency_overrides[get_notifier] = lambda: fake()
            app.dependency_overrides[get_notifier] = lambda: MagicMock()
            app.dependency_overrides.update({get_notifier: lambda: ready, get_repo: lambda: Fake()})
            """,
            "CV050",
        ),
        (
            """
            app.dependency_overrides[get_notifier] = Right
            app.dependency_overrides[get_notifier] = right
            app.dependency_overrides[get_notifier] = Notifier
            app.dependency_overrides[get_notifier] = Named
            app.dependency_overrides[get_number] = fake
            app.dependency_overrides[unknown] = fake
            app.dependency_overrides.pop(get_notifier)
            unknown.setitem(unknown.others, get_notifier, Fake)
            app.dependency_overrides[get_notifier] = lambda: ready
            app.dependency_overrides[get_notifier] = lambda: holder.other
            app.dependency_overrides[get_number] = lambda: given
            app.dependency_overrides[get_notifier] = lambda: None
            app.dependency_overrides[get_clerk] = lambda: given
            app.dependency_overrides[get_assistant] = lambda: given
            app.dependency_overrides[get_options] = lambda: given
            app.dependency_overrides.update({get_notifier: lambda: ready, get_repo: right})
            app.dependency_overrides[get_notifier] = lambda: Right()
            app.dependency_overrides[get_notifier] = lambda one=given: one
            """,
            None,
        ),
        # A lambda has no entry where a function that gives the same has none.
        (
            """
            app.dependency_overrides[get_reader] = lambda: given
            app.dependency_overrides[get_context] = lambda: given
            app.dependency_overrides[unknown] = lambda: given
            app.dependency_overrides[get_desk] = lambda: given
            app.dependency_overrides[get_desk] = mock
            app.dependency_overrides[get_front] = lambda: given
            app.dependency_overrides[get_till] = lambda: given
            app.dependency_overrides[get_other] = lambda: given
            app.dependency_overrides.update({get_notifier: lambda: ready, get_reader: lambda: given})
            """,
            None,
        ),
        # The entry of the analysis for what it does not follow.
        (
            """
            app.dependency_overrides[get_notifier] = unknown
            app.dependency_overrides.setdefault(get_notifier)
            """,
            "CV011",
        ),
    ],
)
def test_what_overrides_a_dependency(tmp_path: Path, overrides: str, code: str | None) -> None:
    """A fake in the place of what a dependency gives needs the coroutines of that."""
    lines = dedent(overrides).strip().splitlines()
    tests = [
        "def test_a(monkeypatch, unknown):\n    def inner(): return Fake()\n"
        f"    given = MagicMock()\n    ready = Right()\n    holder = Holder()\n    {line}\n"
        for line in lines
    ]
    files = APP | {"src/app/shelves.py": SHELVES, "src/app/api.py": OVERRIDDEN}
    found = entries_apart(tmp_path, files, OVERRIDING, tests)
    assert found == ({} if code is None else dict.fromkeys(lines, code))


RESULTS = """
from unittest.mock import DEFAULT, AsyncMock, MagicMock, patch
import pytest
from app import services
from app.crud import crud_books
PATH = "app.services.add_book"
@pytest.fixture
def patched():
    with patch("app.services.add_book") as mock:
        yield mock
"""


@pytest.mark.parametrize(
    ("body", "at"),
    [
        ('with patch("app.services.add_book") as add:\n    add.return_value.label.return_value = 1', 1),
        ('with patch.object(services, "add_book") as add:\n    add.return_value.label.side_effect = [1]', 1),
        ('add = mocker.patch("app.services.add_book")\nadd.return_value.a.b.return_value = 1', 1),
        ('add = patch("app.services.add_book").start()\nadd.return_value.label.return_value = 1', 1),
        ('made = patch("app.services.load")\nadd = made.start()\nadd.return_value.label.return_value = 1', 2),
        ('with patch("app.services.add_book") as add:\n    add.return_value.label.assert_called_once()', 1),
        ('with patch("app.services.add_book") as add:\n    add.return_value.return_value = 1', 1),
        ('with patch("app.services.add_book"):\n    services.add_book.return_value.label.return_value = 1', 1),
        ("services.add_book = MagicMock()\nservices.add_book.return_value.label.return_value = 1", 1),
        ('monkeypatch.setattr(crud_books, "get", MagicMock())\ncrud_books.get.return_value.a.return_value = 1', 1),
        ('patch("app.services.add_book", **{"return_value.label.return_value": 1})', 0),
        ('monkeypatch.setattr(services, "add_book", MagicMock(**{"return_value.label.return_value": 1}))', 0),
        ("patched.return_value.label.return_value = 1\npatched.return_value.other.return_value = 1", 0),
        ('with patch.object(session, "execute") as execute:\n    execute.return_value.all.return_value = []', 1),
        ('patch.object(session, "scalars").start()\nsession.scalars.return_value.all.return_value = []', 1),
        ("with patch(PATH) as add:\n    book = add.return_value\n    book.label.return_value = 1", 2),
        ("label = patched.return_value.label\nlabel.assert_called_once()", 1),
        ("book = patched.return_value\nlabel = book.label\nlabel.return_value = 1", 2),
        ("add = patched\nadd = add.return_value\nadd.label.return_value = 1", 2),
        ("a = patched.return_value\nb = a.next\na = b.last\na.label.return_value = 1", 3),
        ('patch(PATH, **{"return_value.all.return_value.__iter__.return_value": 1})', 0),
        ('with patch("app.services.add_book", MagicMock()) as add:\n    add.return_value.label.return_value = 1', 1),
        ('with patch.object(services, "load", new=MagicMock()) as add:\n    add.return_value.a.side_effect = [1]', 1),
        ('add = mocker.patch("app.services.add_book", MagicMock())\nadd.return_value.label.return_value = 1', 1),
        ("patched(1)\nassert patched.return_value.label.called", 1),
        # What gives something else, or something that a coroutine gives as it is.
        ("book = patched.return_value\nbook.label = 1", None),
        ("book = MagicMock()\npatched.return_value = book\nbook.label.return_value = 1", None),
        ('one = patch("app.services.one", MagicMock()).start()\none.return_value.label.return_value = 1', None),
        ("patched.return_value.__iter__.return_value = iter([1])", None),
        ("patched.return_value.__enter__.return_value.label.return_value = 1", None),
        ("patched.return_value.callback_url = 1", None),
        ('with patch("app.services.add_book") as add:\n    add.return_value.label = 1', None),
        ('with patch("app.services.add_book") as add:\n    add.return_value = MagicMock()', None),
        ('with patch("app.services.add_book") as add:\n    add.assert_called_once()', None),
        ('with patch("app.services.one") as one:\n    one.return_value.label.return_value = 1', None),
        ('with patch("app.services.http.get") as get:\n    get.return_value.json.return_value = 1', None),
        ("mock = MagicMock()\nmock.return_value.label.return_value = 1", None),
        ("unknown.return_value.label.return_value = 1", None),
        ("add = mocker.patch(PATH, return_value=MagicMock())\nadd.return_value.label.return_value = 1", None),
        ("run = patch.object(session, 'get').start()\nrun.return_value = 1\nrun.return_value.a.return_value = 1", None),
    ],
)
def test_methods_of_what_a_mock_returns(tmp_path: Path, body: str, at: int | None) -> None:
    """What an ``AsyncMock`` returns is one too, so a method that is set on it gives a coroutine."""
    lines = body.splitlines()
    source = f"{RESULTS.lstrip()}def test_a(session, monkeypatch, mocker, patched, unknown):\n"
    source += "".join(f"    {line}\n" for line in lines)
    found = converted(tmp_path, test_a=source)
    assert entries_at(found, "test_a", source) == ({} if at is None else {lines[at].strip(): "CV050"})


def test_a_mock_under_a_name_that_is_bound_again(tmp_path: Path) -> None:
    """The last one before counts, so each has its entry where the test uses it, and no line has two."""
    source = """
        from unittest.mock import MagicMock, patch
        from app import services
        from app.shelves import Repo, report
        def test_a():
            with patch("app.services.add_book") as mock:
                one = mock.return_value
                one.label.return_value = 5
            with patch("app.services.add_book", return_value=MagicMock()) as mock:
                mock.return_value.label.return_value = 6
            with patch("app.services.add_book") as mock:
                mock.return_value.label.return_value = 7
        def test_b():
            own = MagicMock()
            report(own, None)
            own = MagicMock(spec=Repo)
            report(own, None)
            own = MagicMock()
            report(own, 1)
        def test_c():
            def give(): return MagicMock()
            report(give(), 2)
            def give(): return MagicMock()
            report(give(), 3)
    """
    found = with_shelves(tmp_path, test_a=source)
    lines = dedent(source).lstrip().splitlines()
    assert [lines[entry.line - 1].strip() for entry in found.entries if entry.code == "CV050"] == [
        "one.label.return_value = 5",
        "mock.return_value.label.return_value = 7",
        "report(own, None)",
        "report(own, 1)",
        "report(give(), 2)",
        "report(give(), 3)",
    ]


def test_what_the_mocks_of_decorators_return(tmp_path: Path) -> None:
    """A test gets them in the order of the decorators, from the last one, and those of its class after them."""
    source = """
        from unittest.mock import patch
        from app import services
        @patch("app.services.gateway", None)
        @patch("app.services.add_book")
        @patch("app.services.one")
        def test_a(one, add, session):
            one.return_value.label.return_value = 1
            add.return_value.label.return_value = 2
        @patch("app.services.load")
        class TestIn:
            @patch("app.services.one")
            def test_b(self, one, load):
                one.return_value.label.return_value = 3
                load.return_value.label.return_value = 4
        class TestPlain:
            def test_c(self): services.add_book(self)
    """
    found = converted(tmp_path, test_a=source)
    assert entries_at(found, "test_a", source) == {
        "add.return_value.label.return_value = 2": "CV050",
        "load.return_value.label.return_value = 4": "CV050",
    }


def test_mocks_on_a_session(tmp_path: Path) -> None:
    """The methods of a session are coroutines like those of the project."""
    source = """
        from unittest.mock import MagicMock
        from kwik.database import create_engine, create_session
        def test_a(session, sync_session, admin_context, monkeypatch):
            own = create_session(create_engine(None))
            monkeypatch.setattr(own, "scalar", lambda _: 1)
            monkeypatch.setattr(session, "scalar", lambda _: 1)
            monkeypatch.setattr(session, "add", lambda _: 1)
            monkeypatch.setattr(sync_session, "scalar", lambda _: 1)
            monkeypatch.setattr(admin_context.session, "flush", MagicMock())
    """
    found = converted(tmp_path, test_a=source)
    assert entries_at(found, "test_a", source) == {'monkeypatch.setattr(session, "scalar", lambda _: 1)': "CV051"}
    assert '(admin_context.session, "flush", AsyncMock())' in found.files["tests/test_a.py"]


# -- clients ---------------------------------------------------------------------------------------------------


CLIENT_USES = """
import asyncio
import functools
from concurrent.futures import ThreadPoolExecutor
from dataclasses import dataclass
from functools import partial
from threading import Thread
from unittest.mock import MagicMock
import pytest
from fastapi import FastAPI
from fastapi.testclient import TestClient
from kwik.testing import IdentityAwareTestClient
from vendor import wrap

@dataclass
class Box:
    client: object
class Holder: ...
class Kept:
    def __init__(self, client): self.client = client
class Own(TestClient): ...
STATE = {}
other = TestClient(FastAPI())

def read(c): return c.get("/")
def give(c): return c, 1
@pytest.fixture
def mine(): return TestClient(FastAPI())
@pytest.fixture
def both(client): return client, 1
"""


@pytest.mark.parametrize(
    ("uses", "code"),
    [
        # What a client of 2.0 does as well.
        (
            """
            client.headers["X-Name"] = "a"
            client.cookies.set("a", "b")
            assert client.base_url and client.app and isinstance(client, TestClient)
            print(client)
            wrap(nothing)
            own = client
            IdentityAwareTestClient(client).clear_token_cache()
            Thread(target=wrap()).start()
            assert client.build_request("GET", "/") and getattr(client, "headers")
            assert getattr(client, "get")("/") and getattr(client, unknown)("/")
            assert getattr(identity, "get_as")(None, "/") and getattr(identity, unknown)(None, "/")
            own = client.sibling(client_address=("a", 1)); own.get("/")
            anonymous.get("/")
            c, number = client, 1; c.get("/")
            first, (number, nested) = both, (1, client); first[0].get("/"); nested.get("/")
            pair = client, 1; pair[0].get("/")
            both[0].get("/"); print(both)
            given = give(client); given[0].get("/")
            kept = Kept(client); kept.client.get("/"); Kept(kept.client).client.get("/")
            ident, number = identity, 1; ident.get_as(None, "/")
            users = identity, 1; users[0].get_as(None, "/")
            number, (_, made) = 1, (2, IdentityAwareTestClient(client)); made.get_as(None, "/")
            user[0].get_as(None, "/"); by, number = user; by.get_as(None, "/")
            assert other.get("/") and mine.get("/")
            mocked = MagicMock(spec=TestClient)
            """,
            None,
        ),
        # What it does not have, or does in another way.
        (
            """
            with client: pass
            with client.stream("GET", "/") as streamed: pass
            with client.websocket_connect("/") as socket: pass
            client.close()
            TestClient(FastAPI(), raise_server_exceptions=False)
            Own(FastAPI())
            Thread(target=client.get, args=("/",)).start()
            Thread(target=read, args=(client,)).start()
            Thread(target=identity.get_as, args=(None, "/")).start()
            asyncio.to_thread(partial(client.get, "/"))
            ThreadPoolExecutor().map(client.get, ["/"])
            with ThreadPoolExecutor() as pool: pool.map(lambda path: client.get(path), ["/"])
            unknown.map(client.get, ["/"])
            """,
            "CV061",
        ),
        # What takes it away from what is followed.
        (
            """
            get = client.get
            functools.partial(client.post, "/")
            get = getattr(client, "get")
            get = getattr(client, unknown)
            get = identity.get_as
            functools.partial(identity.token_for, None)
            get = getattr(identity, "get_as")
            get = getattr(identity, unknown)
            calls = [identity.get_as]
            unknown.client, unknown.number = client, 1
            first, *rest = client, 1
            tail = *STATE, client
            for one in (client, other): one.get("/")
            for one in (client, client): one.get("/")
            wrap((client, 1))
            def each(): yield client, 1
            wrap(both)
            wrap(*both)
            pairs = [both]
            STATE["both"] = both
            Holder.both = client, 1
            wrap(client)
            Box(client)
            clients = [client]
            clients = {"a": client}
            STATE["client"] = client
            Holder.missing = client
            unknown.client = client
            identities = [IdentityAwareTestClient(client), identity]
            give = lambda: client
            """,
            "CV011",
        ),
    ],
)
def test_uses_of_the_client(tmp_path: Path, uses: str, code: str | None) -> None:
    """What stays as it is and does not work with an async client is reported once."""
    lines = dedent(uses).strip().splitlines()
    body = "".join(f"    {line}\n" for line in lines)
    source = (
        f"{CLIENT_USES.lstrip()}@pytest.fixture\ndef identity(client): return IdentityAwareTestClient(client)\n"
        '@pytest.fixture\ndef anonymous(client): return client.sibling(client_address=("a", 1))\n'
        "@pytest.fixture\ndef nothing(): ...\n@pytest.fixture\ndef user(identity): return identity, 1\n"
        f"def test_a(client, unknown, mine, identity, anonymous, nothing, both, user):\n{body}"
    )
    found = converted(tmp_path, test_a=source)
    at = entries_at(found, "test_a", source)
    assert at.pop("other = TestClient(FastAPI())") == "CV061"
    assert at.pop("def mine(): return TestClient(FastAPI())") == "CV061"
    assert at == ({} if code is None else dict.fromkeys(lines, code))
    if code is None:
        # Each request is awaited, but for those of the two sync clients, and what only builds one.
        others = ("other.get", "mine.get", "build_request")
        assert found.files["tests/test_a.py"].count("await ") == uses.count('"/")') - len(others)


@pytest.mark.parametrize(
    ("given", "code"),
    [
        ("status(client)", "CV011"),
        ("Api(client).status()", "CV011"),
        ("assert Api(1).check(client)", "CV011"),
        ("status(client.get('/'))", None),
        ("status(1); Api(1)", None),
    ],
)
def test_a_client_that_the_application_gets(tmp_path: Path, given: str, code: str | None) -> None:
    """Its code is not read for clients: what it does with one has to be looked at, as in a helper for tests there."""
    helper = (
        "def status(client): return client.get('/').status_code\nclass Api:\n"
        "    def __init__(self, client): self.client = client\n    def status(self): return status(self.client)\n"
        "    def check(self, client): return status(client)\n"
    )
    source = f"from app.testing import Api, status\ndef test_a(client):\n    {given}\n"
    files = APP | {"src/app/testing.py": helper, "tests/test_a.py": source}
    found = of_tests(convert_files(tmp_path, {name: dedent(text).lstrip() for name, text in files.items()}))
    assert entries_at(found, "test_a", source) == ({} if code is None else {given: code})


MANAGERS = """
import pytest
from contextlib import asynccontextmanager, contextmanager, nullcontext
from fastapi import FastAPI
from fastapi.testclient import TestClient
from kwik.testing import KwikClient
from kwik.testing.fixtures import bind_app_sessions
app = FastAPI()
@contextmanager
def as_user(client, token):
    client.headers["Authorization"] = token
    yield client
@asynccontextmanager
async def as_other(client, token):
    client.headers["Authorization"] = token
    yield client
@contextmanager
def chosen(client, other):
    if other: yield client
    else: yield client.sibling()
def through(client): return as_user(client, "x")
class LoggedIn:
    def __init__(self, client): self.client = client
    def __enter__(self): return self.client
    def __exit__(self, *_): ...
class Holding:
    def __init__(self, client): self.client = client
    async def __aenter__(self): return self
    async def __aexit__(self, *_): ...
@asynccontextmanager
async def client_for(app, session):
    async with bind_app_sessions(app, session):
        yield KwikClient(app)
@asynccontextmanager
async def entered(app, session):
    async with bind_app_sessions(app, session), KwikClient(app) as made:
        yield made
@contextmanager
def by_hand():
    with TestClient(app) as made: yield made
async def ask(api: KwikClient): api.get("/a")
@pytest.fixture
def user(client):
    with as_user(client, "x") as api: yield api
"""


AT_A_MANAGER = {
    "with unknown(client) as api: api.get('/')": "CV011",
    "with (as_user(client, 'x') if unknown else by_hand()) as api: api.get('/')": "CV061",
}
"""What stands at a context manager whose client is not known to be that of kwik."""


@pytest.mark.parametrize(
    ("line", "is_awaited"),
    [
        ("with as_user(client, 'x') as api: api.get('/')", True),
        ("async with as_other(client, 'x') as api: api.get('/')", True),
        ("with chosen(client, 1) as api: api.get('/')", True),
        ("with through(client) as api: api.get('/')", True),
        ("with LoggedIn(client) as api: api.get('/')", True),
        ("async with Holding(client) as api: api.client.get('/')", True),
        ("with nullcontext(client) as api: api.get('/')", True),
        ("with as_user(client, 'x') as one, as_user(one, 'y') as api: api.get('/')", True),
        ("user.get('/')", True),
        # What stands there once the entry of a client that is made by hand is followed.
        ("async with client_for(app, session) as api: api.get('/')", True),
        ("async with entered(app, session) as api: api.get('/')", True),
        ("async with KwikClient(app) as api: api.get('/')", True),
        ("api: KwikClient = unknown(); api.get('/')", True),
        ("given = as_user(client, 'x')\n    with given as api: api.get('/')", True),
        # The same name for the same client.
        ("with as_user(client, 'x') as api: pass\n    with as_user(client, 'y') as api: api.get('/')", True),
        ("with LoggedIn(client) as api: pass\n    with nullcontext(client) as api: api.get('/')", True),
        ("given = as_user(client, 'x')\n    with given as api: pass\n    with given as api: api.get('/')", True),
        ("with (as_user(client, 'x') if unknown else nullcontext(client)) as api: api.get('/')", True),
        ("with (as_user(client, 'x') if unknown else by_hand()) as api: api.get('/')", False),
        ("with by_hand() as api: api.get('/')", False),
        ("with unknown(client) as api: api.get('/')", False),
    ],
)
def test_a_client_that_a_context_manager_gives(tmp_path: Path, line: str, is_awaited: bool) -> None:  # noqa: FBT001
    """Its requests are awaited like those of the client that the manager gets."""
    source = f"{MANAGERS.lstrip()}async def test_a(client, session, user, unknown):\n    {line}\n"
    found = converted(tmp_path, test_a=source)
    out, asked = found.files["tests/test_a.py"], line.rpartition(" ")[2]
    assert (f"await {asked}" in out) == is_awaited
    assert 'async def ask(api: KwikClient): await api.get("/a")' in out
    at = entries_at(found, "test_a", source)
    assert at.pop("with TestClient(app) as made: yield made") == "CV061"
    assert at == ({line: AT_A_MANAGER[line]} if line in AT_A_MANAGER else {})


@pytest.mark.parametrize(
    ("spec", "is_reported"), [("spec=AsyncSession", False), ("AsyncSession", False), ("spec=Session", True), ("", True)]
)
def test_an_override_with_an_async_mock(tmp_path: Path, spec: str, is_reported: bool) -> None:  # noqa: FBT001
    """One that is as the entry for it says has none."""
    source = (
        f"from unittest.mock import MagicMock\nfrom sqlalchemy.ext.asyncio import AsyncSession\n{OVERRIDES.lstrip()}"
        f"async def test_a():\n    fake = MagicMock({spec})\n    async def give(): yield fake\n"
        "    app.dependency_overrides[_get_session] = give\n"
    )
    assert [one.code for one in converted(tmp_path, test_a=source).entries] == ["CV055"] * is_reported


SMALL = "import pytest\nfrom fastapi import FastAPI\nfrom fastapi.testclient import TestClient\nown = FastAPI()\n"
OWN_APPS = """
import pytest
from fastapi import FastAPI
from fastapi.testclient import TestClient
from kwik import Kwik
from kwik.dependencies.session import _get_session
from kwik.testing import IdentityAwareTestClient
from app.services import router
from app.main import app, make_app
own = FastAPI()
def own_db(): ...
def built(*routers): return Kwik(settings=None, api_router=routers[0])
def with_session(session):
    kwik = Kwik(settings=None, api_router=router)
    kwik.app.dependency_overrides[_get_session] = lambda: session
    return kwik.app
def recording(app): return lambda scope, receive, send: app(scope, receive, send)
def made(): ...
def with_factory():
    app = FastAPI()
    app.state.SessionLocal = made
    return app
def lifespan(app):
    app.state.SessionLocal = made
    yield
@pytest.fixture
def small(): return FastAPI()
@pytest.fixture
def seeded(session): session.flush()
@pytest.fixture
def bound(session): return with_session(session)
"""


@pytest.mark.parametrize(
    ("body", "severity"),
    [
        ("TestClient(own)", "review"),
        ("TestClient(FastAPI())", "review"),
        ("TestClient(small)", "review"),
        ("TestClient(built(router).app)", "review"),
        ("TestClient(recording(built(router).app))", "review"),
        ("with TestClient(app=own) as c: c.get('/')", "review"),
        # Not of the test's own, or with the session of the test.
        ("TestClient(app)", "edit"),
        ("TestClient(make_app())", "edit"),
        ("TestClient(kwik_app.app)", "edit"),
        ("TestClient(unknown)", "edit"),
        ("TestClient(with_session(session))", "edit"),
        ("TestClient(bound)", "edit"),
        ("own.dependency_overrides[_get_session] = lambda: session\n    TestClient(own)", "edit"),
        ("k = built(router)\n    k.app.dependency_overrides[own_db] = lambda: session\n    TestClient(k.app)", "edit"),
        ("own.dependency_overrides[own_db] = lambda: 1\n    TestClient(own)", "review"),
        ("session.flush()\n    TestClient(own)", "edit"),
        # Its requests get their sessions from what the test puts there, which is a factory of sync ones.
        ("own.state.SessionLocal = made\n    TestClient(own)", "edit"),
        ("small.state.SessionLocal = made\n    TestClient(small)", "edit"),
        ("k = built(router)\n    k.app.state.SessionLocal = made\n    TestClient(k.app)", "edit"),
        ("monkeypatch.setattr(own.state, 'SessionLocal', made, raising=False)\n    TestClient(own)", "edit"),
        ("setattr(own.state, 'SessionLocal', made)\n    TestClient(own)", "edit"),
        ("with patch.object(own.state, 'SessionLocal', made, create=True): TestClient(own)", "edit"),
        ("monkeypatch.setattr(own.state, 'settings', made)\n    TestClient(own)", "review"),
        ("TestClient(with_factory())", "edit"),
        ("TestClient(FastAPI(lifespan=lifespan))", "edit"),
        ("own.state.settings = made\n    TestClient(own)", "review"),
        ("FastAPI().state.SessionLocal = made\n    TestClient(own)", "review"),
        # What only makes rows does not give the session to the application.
        ("user_factory()\n    TestClient(own)", "review"),
        ("client.get('/')\n    TestClient(own)", "review"),
        ("engine.connect()\n    TestClient(own)", "review"),
        ("seeded\n    TestClient(own)", "edit"),
        ("admin_context\n    TestClient(own)", "edit"),
        # What sends requests as a user awaits those of the client.
        ("c = TestClient(own)\n    IdentityAwareTestClient(c, unknown)", "edit"),
    ],
)
def test_a_client_of_an_application_of_the_tests(tmp_path: Path, body: str, severity: str) -> None:
    """It works as it is, unless its requests have to share the session of the test, or something awaits them."""
    main = "from fastapi import FastAPI\napp = FastAPI()\ndef make_app(): return FastAPI()\n"
    requested = ("session", "small", "bound", "kwik_app", "unknown", "user_factory", "client", "seeded", "engine")
    names = [name for name in (*requested, "admin_context", "monkeypatch") if re.search(rf"\b{name}\b", body)]
    source = f"{OWN_APPS.lstrip()}from unittest.mock import patch\ndef test_a({', '.join(names)}):\n    {body}\n"
    files = APP | {"src/app/main.py": main, "tests/test_a.py": source}
    found = of_tests(convert_files(tmp_path, {name: dedent(text).lstrip() for name, text in files.items()}))
    [entry] = [one for one in found.entries if one.code == "CV061"]
    assert entry.severity == severity
    assert (entry.fix or "").startswith("leave it") == (severity == "review")


@pytest.mark.parametrize(
    ("source", "has_lifespan"),
    [
        ("def test_a():\n    with TestClient(own) as c: c.get('/')\n", True),
        ("def test_a():\n    TestClient(own).get('/')\n", False),
        ("def make(): return TestClient(own)\ndef test_a():\n    with make() as c: c.get('/')\n", True),
        ("def make(): return TestClient(own)\ndef test_a(): make().get('/')\n", False),
        ("def make(): return TestClient(own)\n@pytest.fixture\ndef c():\n    with make() as c: yield c\n", True),
        ("def test_a():\n    c = TestClient(own)\n    with c: c.get('/')\n", True),
    ],
)
def test_the_lifespan_of_a_client_that_is_made_by_hand(tmp_path: Path, source: str, has_lifespan: bool) -> None:  # noqa: FBT001
    """The advice names it where a ``with`` enters the client, also when a helper makes it for that."""
    [entry] = [one for one in converted(tmp_path, test_a=f"{SMALL}{source}").entries if one.code == "CV061"]
    assert ("LifespanTask(app)" in (entry.fix or "")) == has_lifespan
    assert "where `session` is the fixture of that name" in (entry.fix or "")


GIVE_A_MANAGER = """
@pytest.fixture
def login(client):
    @contextmanager
    def _login(name):
        client.headers["Authorization"] = name
        yield client
    return _login
@pytest.fixture
def login_later(client):
    @asynccontextmanager
    async def _login(name): yield client
    yield _login
@pytest.fixture
def through_it(login): return login
@pytest.fixture
def calling(client):
    def _login(name): return as_user(client, name)
    return _login
@pytest.fixture
def class_of(client):
    class Entering:
        def __enter__(self): return client
        def __exit__(self, *_): ...
    return Entering
@pytest.fixture
def logged_in(client):
    given = as_user(client, "x")
    return given
@pytest.fixture
def entering(client): return LoggedIn(client)
@pytest.fixture
def api_of(login):
    with login("x") as api: yield api
@pytest.fixture
def api_in(logged_in):
    with logged_in as api: yield api
@pytest.fixture
def own():
    @contextmanager
    def _own():
        with TestClient(app) as made: yield made
    return _own
@pytest.fixture
def itself(itself): return itself
@pytest.fixture
def giving(): return as_user
def of_any(manager): return manager("x")
def entered_in(given):
    made = as_user(given, "x")
    with made as c: return c
def fetch(manager):
    with manager("x") as api: return api.get("/")
"""


ALSO_AT = {
    "with of_any(login) as api: pass\n    with of_any(own) as api: api.get('/')": {"CV061"},
    "with giving(client, 'x') as api: pass\n    with giving(request, 'x') as api: api.get('/')": {"CV011", "CV061"},
    "api = entered_in(client)\n    api = entered_in(request)\n    api.get('/')": {"CV061"},
}
"""What stands there when something else than the client of kwik may have the name as well."""


@pytest.mark.parametrize(
    ("line", "is_awaited"),
    [
        ("with login('x') as api: api.get('/')", True),
        ("async with login_later('x') as api: api.get('/')", True),
        ("with through_it('x') as api: api.get('/')", True),
        ("with calling('x') as api: api.get('/')", True),
        ("with class_of() as api: api.get('/')", True),
        ("with request.getfixturevalue('login')('x') as api: api.get('/')", True),
        ("given = login('x')\n    with given as api: api.get('/')", True),
        ("with login('x') as one, as_user(one, 'y') as api: api.get('/')", True),
        ("with logged_in as api: api.get('/')", True),
        ("with entering as api: api.get('/')", True),
        ("with login('x') as api: pass\n    with login('y') as api: api.get('/')", True),
        ("with entering as api: pass\n    with entering as api: api.get('/')", True),
        ("with of_any(login) as api: pass\n    with of_any(calling) as api: api.get('/')", True),
        ("api_of.get('/')", True),
        ("api_in.get('/')", True),
        ("with of_any(login) as api: pass\n    with of_any(own) as api: api.get('/')", False),
        ("with giving(client, 'x') as api: pass\n    with giving(request, 'x') as api: api.get('/')", False),
        ("api = entered_in(client)\n    api = entered_in(client)\n    api.get('/')", True),
        ("api = entered_in(client)\n    api = entered_in(request)\n    api.get('/')", False),
        ("fetch(login)", True),
        ("with own() as api: api.get('/')", False),
        ("with itself as api: api.get('/')", False),
    ],
)
def test_a_client_that_the_context_manager_of_a_fixture_gives(
    tmp_path: Path,
    line: str,
    is_awaited: bool,  # noqa: FBT001
) -> None:
    """It is the client that the manager gives, whether the fixture is the manager or gives what makes it."""
    own = "login, login_later, through_it, calling, class_of, logged_in, entering, api_of, api_in, own, itself, giving"
    header = f"{MANAGERS}{GIVE_A_MANAGER.lstrip()}".lstrip()
    source = f"{header}async def test_a(client, request, {own}):\n    {line}\n"
    found = converted(tmp_path, test_a=source)
    asked = line.rpartition("\n")[2].rpartition(": ")[2].strip()
    assert (f"await {asked}" in found.files["tests/test_a.py"]) == is_awaited
    at = entries_at(found, "test_a", source)
    assert {code for one in line.split("\n") for code in [at.get(one.strip())] if code} == ALSO_AT.get(line, set())


@pytest.mark.parametrize(
    ("call", "codes"),
    [
        ("wrap(lambda: services.add_book(MagicMock()))", "CV030 CV050"),
        ("any(services.add_book(MagicMock()) for _ in 'ab')", "CV034 CV050"),
        ("functools.partial(services.add_book, MagicMock())()", "CV022 CV050"),
        ("await asyncio.to_thread(services.add_book, MagicMock())", "CV050"),
        ("await asyncio.to_thread(services.add_book, context=MagicMock())", "CV050"),
        ("await asyncio.to_thread(services.one)", ""),
        ("monkeypatch.setattr(services, 'load', lambda _: services.add_book(MagicMock()))", "CV050"),
        ("event.listen(session, 'after_commit', lambda _: services.add_book(MagicMock()))", "CV050 CV072"),
    ],
)
def test_a_mock_in_a_call_that_has_an_entry(tmp_path: Path, call: str, codes: str) -> None:
    """The mock has its own as well: once the call is corrected, nothing shows that it needs a coroutine."""
    source = (
        "import asyncio\nimport functools\nfrom unittest.mock import MagicMock\nfrom sqlalchemy import event\n"
        f"from vendor import wrap\nfrom app import services\nasync def test_a(session, monkeypatch):\n    {call}\n"
    )
    found = converted(tmp_path, test_a=source)
    assert entries_at(found, "test_a", source) == ({call: codes} if codes else {})


GIVEN_DIRECTLY = """
from unittest.mock import AsyncMock, MagicMock, Mock, patch
import pytest
from kwik import Kwik
from kwik.crud import Context
from sqlalchemy.ext.asyncio import AsyncSession
from app.crud import crud_books
from fastapi.testclient import TestClient
from kwik.auth import AuthSessionStore, InMemoryAuthSessionStore, open_session, refresh_session, revoke_session
from kwik.testing import IdentityAwareTestClient
class Own(Kwik): ...
class Plain:
    def get(self, session_id): return 1
def awaited(): return crud_books.get(entity_id=1, context=None)
def plain(): return 1
async def waits(fn): return await fn()
def calls(fn): return fn()
@pytest.fixture
def fake(): return MagicMock()
"""


@pytest.mark.parametrize(
    ("body", "code"),
    [
        # What takes the place of a coroutine of a session or of the client gives one: nothing is left to do.
        ("monkeypatch.setattr(session, 'commit', awaited)", None),
        ("monkeypatch.setattr(session, 'scalar', partial(awaited))", None),
        ("monkeypatch.setattr(client, 'get', awaited)", None),
        ("patch.object(session, 'flush', awaited)", None),
        # The mock becomes an ``AsyncMock``, which awaits what it wraps.
        ("monkeypatch.setattr('app.crud.crud_books.get', MagicMock(wraps=awaited))", None),
        ("monkeypatch.setattr('app.crud.crud_books.get', MagicMock(side_effect=awaited))", None),
        # A plain method of it is another matter, and so is an object that nobody knows.
        ("monkeypatch.setattr(session, 'add', awaited)", "CV022"),
        ("monkeypatch.setattr(unknown, 'commit', awaited)", "CV022"),
        # A lambda gives its coroutine to what awaits it, or to what does not.
        ("asyncio.run(waits(lambda: crud_books.get(entity_id=1, context=None)))", None),
        ("asyncio.run(waits(lambda: awaited()))", None),
        ("asyncio.run(waits(lambda: unknown.commit()))", None),
        ("asyncio.run(waits(lambda: client.get('/')))", None),
        ("calls(lambda: awaited())", "CV030"),
        ("asyncio.run(waits(lambda: [awaited()]))", "CV030"),
        # A coroutine of kwik awaits its session, or that of its context.
        ("crud_books.get(entity_id=1, context=MagicMock())", "CV050"),
        ("crud_books.get(entity_id=1, context=fake)", "CV050"),
        ("crud_books.get(entity_id=1, context=Context(session=MagicMock(), user=None))", "CV050"),
        (
            "one = MagicMock(); crud_books.get(entity_id=1, context=one); crud_books.get(entity_id=2, context=one)",
            "CV050",
        ),
        ("crud_books.get(entity_id=1, context=Context(session=MagicMock(spec=AsyncSession), user=None))", None),
        ("with patch('app.crud.crud_books.get'): crud_books.get(entity_id=1, context=MagicMock())", None),
        ("crud_books.get(entity_id=1, context=admin_context)", None),
        ("crud_books.get(entity_id=MagicMock(), context=admin_context)", None),
        # An application awaits its seed, and refuses what is no coroutine function, whatever a call of it does.
        ("Kwik(settings=None, seed_db=MagicMock())", "CV050"),
        ("Kwik(settings=None, seed_db=MagicMock(side_effect=ValueError))", "CV050"),
        ("Kwik(settings=None, seed_db=fake)", "CV050"),
        ("one = Mock(); app = Own(settings=None, seed_db=one)", "CV050"),
        ("Kwik(settings=None, seed_db=AsyncMock())", None),
        ("Kwik(settings=MagicMock(), seed_db=None)", None),
        ("def seed(session, settings): session.add(1)\n    Kwik(settings=None, seed_db=seed)", None),
        # It refuses a store with a method that is none, too.
        ("Kwik(settings=None, auth_session_store=MagicMock())", "CV050"),
        ("Own(settings=None, auth_session_store=fake)", "CV050"),
        ("Kwik(settings=None, auth_session_store=Mock(get=AsyncMock()))", "CV050"),
        ("Kwik(settings=None, auth_session_store=Mock(spec=AuthSessionStore))", None),
        ("Kwik(settings=None, auth_session_store=MagicMock(spec=InMemoryAuthSessionStore))", None),
        ("Kwik(settings=None, auth_session_store=AsyncMock())", None),
        ("Kwik(settings=None, auth_session_store=InMemoryAuthSessionStore())", None),
        # The functions for sessions of users await the store.
        ("open_session(user_id=1, settings=None, store=MagicMock())", "CV050"),
        ("revoke_session(session_id='a', store=fake)", "CV050"),
        ("refresh_session(refresh_token='a', settings=None, context=1, store=MagicMock(rotate=AsyncMock()))", "CV050"),
        (
            "refresh_session(refresh_token='a', settings=None, context=1, store=Plain())",
            None,
        ),  # its methods are converted
        ("open_session(user_id=1, settings=None, store=MagicMock(spec=AuthSessionStore))", None),
        ("open_session(user_id=1, settings=None, store=MagicMock(create=AsyncMock()))", None),
        ("open_session(user_id=1, settings=None, store=InMemoryAuthSessionStore())", None),
        # The client for users awaits the one that it is given, when it sends a request.
        ("IdentityAwareTestClient(Mock(spec=TestClient), 1).get_as(1, '/')", "CV050"),
        ("inner = MagicMock(); api = IdentityAwareTestClient(client=inner, settings=1); api.post_as(1, '/')", "CV050"),
        ("IdentityAwareTestClient(Mock(spec=TestClient), 1).token_for(1)", None),
        ("IdentityAwareTestClient(Mock(spec=httpx2.AsyncClient), 1).get_as(1, '/')", None),
        ("IdentityAwareTestClient(Mock(get=AsyncMock()), 1).get_as(1, '/')", None),
        ("IdentityAwareTestClient(AsyncMock(), 1).get_as(1, '/')", None),
    ],
)
def test_what_a_test_gives_to_known_code(tmp_path: Path, body: str, code: str | None) -> None:
    """It has one entry where a coroutine is lost or missing, and none where it is awaited."""
    header = f"import asyncio\nfrom functools import partial\n{GIVEN_DIRECTLY.lstrip()}"
    test = f"def test_a(session, client, admin_context, monkeypatch, unknown, fake):\n    {body}\n"
    found = entries_apart(tmp_path, APP, header, [test])
    assert found == ({} if code is None else {body: code})


STORES = """
class DbStore:
    def create(self, session): ...
    def get(self, session_id): ...
    def update(self, session): ...
    def rotate(self, session_id, *, expected_token_id, new_token_id, expires_at, rotated_at): ...
    def revoke(self, session_id, *, at): ...
class Whole(DbStore):
    def revoke_user(self, user_id, *, at, except_session_id=None): ...
class Lacking:
    def get(self, session_id): ...
class Half(DbStore):
    def revoke_user(self, user_id, *, at, except_session_id=None): ...
"""
SERVED = "from kwik import Kwik\nfrom app.stores import {0}\napp = Kwik(settings=None, auth_session_store={0}())\n"
TO_KWIK = "Kwik(auth_session_store={})"


@pytest.mark.parametrize(
    ("call", "codes"),
    [
        (TO_KWIK.format("MagicMock(spec=Whole)"), []),
        (TO_KWIK.format("Mock(spec_set=Whole)"), []),
        (TO_KWIK.format("Mock(spec=Whole())"), []),
        ("revoke_session(session_id='a', store=MagicMock(spec=Whole))", []),
        # 1.18 did without `revoke_user`, and 2.0 does not
        (TO_KWIK.format("MagicMock(spec=DbStore)"), ["CV050"]),
        ("revoke_user_sessions(user_id=1, store=MagicMock(spec=DbStore))", ["CV050"]),
        (TO_KWIK.format("MagicMock(spec=Half)"), ["CV050"]),
        (TO_KWIK.format("MagicMock(spec=Lacking)"), ["CV050"]),
        (TO_KWIK.format("MagicMock()"), ["CV050"]),
    ],
)
def test_a_mock_with_the_store_of_the_project_as_its_spec(tmp_path: Path, call: str, codes: list[str]) -> None:
    """It has the coroutines of the class, also when an earlier run made them."""
    source = (
        "from unittest.mock import MagicMock, Mock\nfrom kwik import Kwik\n"
        "from kwik.auth import revoke_session, revoke_user_sessions\n"
        f"from app.stores import DbStore, Half, Lacking, Whole\ndef test_a():\n    {call}\n"
    )
    served = {f"src/app/{name.lower()}.py": SERVED.format(name) for name in ("DbStore", "Whole")}
    first = converted_with(tmp_path / "first", {"src/app/stores.py": STORES} | served, source)
    again = convert_files(tmp_path / "again", first.files)
    assert "async def get(" in first.files["src/app/stores.py"]
    for found in (first, again):
        # The application is given `DbStore` too, which 2.0 refuses
        assert [entry.code for entry in of_tests(found).entries if entry.code != "CV028"] == codes


def test_a_seed_that_is_a_mock(tmp_path: Path) -> None:
    """The entry says what the application does, and what to give it."""
    source = (
        "from unittest.mock import Mock\nfrom kwik import Kwik\ndef test_a():\n    seed = Mock()\n"
        "    Kwik(settings=None, seed_db=seed)\n    Kwik(settings=None, seed_db=seed)\n"
    )
    [entry] = converted(tmp_path, test_a=source).entries
    assert (entry.code, entry.line) == ("CV050", 5)
    assert entry.message == (
        "in 2.0 `Kwik` awaits its `seed_db`, and raises a `TypeError` for the mock that is given here: it is no "
        "coroutine function"
    )
    assert entry.fix == "give it an `AsyncMock`"


def test_what_is_said_of_a_store_and_a_client(tmp_path: Path) -> None:
    """The entries name what is awaited, and the class for the mock."""
    source = (
        "from unittest.mock import Mock\nfrom fastapi.testclient import TestClient\n"
        "from kwik.auth import open_session\n"
        "from kwik.testing import IdentityAwareTestClient\ndef test_a(settings):\n"
        "    open_session(user_id=1, settings=settings, store=Mock())\n"
        "    IdentityAwareTestClient(Mock(spec=TestClient), settings).get_as(1, '/')\n"
    )
    store, client = converted(tmp_path, test_a=source).entries
    assert store.message == (
        "in 2.0 `kwik.auth.service.open_session` awaits `store.create`, and the mock that is given here as `store` has "
        "no coroutine for that"
    )
    assert (store.fix or "").startswith("give the mock the class whose place it takes as `spec=...`")
    assert client.message == (
        "in 2.0 `kwik.testing.client.IdentityAwareTestClient` awaits `client.get`, and the mock that is given here as "
        "`client` has no coroutine for that"
    )
    assert client.fix == "give the mock `spec=httpx2.AsyncClient`"


@pytest.mark.parametrize(
    ("made", "code"),
    [
        ("IdentityAwareTestClient(TestClient(app))", "CV061"),
        ("IdentityAwareTestClient(Mock(spec=TestClient))", "CV023"),
        ("IdentityAwareTestClient(client=mine, settings=None)", "CV023"),
        ("IdentityAwareTestClient(mine, None)", "CV023"),
        ("IdentityAwareTestClient(unknown)", "CV023"),
        ("Own(mine)", "CV023"),
        ("IdentityAwareTestClient(mine, settings)", None),
        ("IdentityAwareTestClient(mine, settings=settings)", None),
        ("IdentityAwareTestClient(mine, **unknown)", None),
        ("IdentityAwareTestClient(client)", None),
        ("IdentityAwareTestClient(client.sibling())", None),
        ("IdentityAwareTestClient(KwikClient(app))", None),
        # The lifespan of the application has given it settings.
        ("IdentityAwareTestClient(started)", None),
        ("Other(mine)", None),
    ],
)
def test_an_identity_client_without_settings(tmp_path: Path, made: str, code: str | None) -> None:
    """In 1.x it could log in with the form for that; in 2.0 it raises at the first request."""
    header = """
        from unittest.mock import Mock
        import pytest
        from fastapi import FastAPI
        from fastapi.testclient import TestClient
        from kwik.testing import IdentityAwareTestClient, KwikClient
        app = FastAPI()
        class Own(IdentityAwareTestClient): ...
        class Other(IdentityAwareTestClient):
            def __init__(self, client): super().__init__(client, make_settings())
        @pytest.fixture
        def mine(): return TestClient(app)
        @pytest.fixture
        def started():
            with TestClient(app) as made: yield made
    """
    source = f"{dedent(header).lstrip()}def test_a(client, mine, started, unknown, settings):\n    {made}\n"
    found = converted(tmp_path, test_a=source)
    at = entries_at(found, "test_a", source)
    assert [at.pop(line) for line in ("def mine(): return TestClient(app)", "with TestClient(app) as made: yield made")]
    assert at == ({} if code is None else {made: code})


def test_a_client_in_a_thread_that_the_analysis_knows(tmp_path: Path) -> None:
    """It says what to do, or does it, where the client has a type of its own."""
    lines = [
        "asyncio.to_thread(identity.token_for, None)",
        "asyncio.to_thread(self.identity.token_for, None)",
        "Thread(target=self.identity.token_for).start()",
        "await asyncio.to_thread(identity.token_for, None)",
        "ThreadPoolExecutor().submit(self.identity.token_for, None)",
        "await asyncio.to_thread(self.identity.token_for, None)",
    ]
    source = (
        "import asyncio\nfrom concurrent.futures import ThreadPoolExecutor\nfrom threading import Thread\n"
        "import pytest\n"
        "from kwik.testing import IdentityAwareTestClient\n"
        "class TestIn:\n    @pytest.fixture(autouse=True)\n    def setup(self, client):\n"
        "        self.identity = IdentityAwareTestClient(client)\n"
        f"    async def test_a(self, identity: IdentityAwareTestClient):\n{indent('\n'.join(lines), ' ' * 8)}\n"
    )
    found = converted(tmp_path, test_a=source)
    # A function has one entry for all threads that the analysis reports.
    assert entries_at(found, "test_a", source) == {lines[0]: "CV022", lines[2]: "CV061"}
    for name in ("identity", "self.identity"):
        assert f"{' ' * 8}await {name}.token_for(None)\n" in found.files["tests/test_a.py"]


@pytest.mark.parametrize(
    "request_",
    [
        *('api.client.get("/")', 'getattr(api.client, "get")("/")', '[api.client][0].get("/")'),
        *('functools.partial(api.client.get, "/")()', "wrap(api.client)"),
        'patch.object(api.client, "get", api.client.post)',
    ],
)
def test_a_client_that_is_kwiks_for_some_callers(tmp_path: Path, request_: str) -> None:
    """Nothing shows that the requests are coroutines for all of them, so they stay, with one entry in a function."""
    source = f"""
        import functools
        from unittest.mock import patch
        import pytest
        from fastapi import FastAPI
        from fastapi.testclient import TestClient
        from vendor import wrap
        class Api:
            def __init__(self, client): self.client = client
        @pytest.fixture
        def api(client): return Api(client)
        @pytest.fixture
        def other(): return Api(TestClient(FastAPI()))
        def test_a(api):
            assert {request_}
            assert {request_}
    """
    found = converted(tmp_path, test_a=source)
    assert [(entry.code, "`api.client` is kwik's" in entry.message) for entry in found.entries] == [
        ("CV061", False),
        ("CV061", True),
    ]
    assert found.files["tests/test_a.py"] == dedent(source).lstrip()


def test_what_the_analysis_reports_has_no_second_entry(tmp_path: Path) -> None:
    """
    The finding for a call, or for what is registered, comes first: what else is wrong there follows from it.

    A mock without a coroutine does not: once the call is corrected, nothing would show that it needs one.
    """
    source = """
        from unittest.mock import MagicMock
        from fastapi import BackgroundTasks
        from app import services
        def test_a(request):
            client = request.getfixturevalue("client")
            def act(tasks: BackgroundTasks):
                tasks.add_task(client.get, "/")
        def test_b():
            books = services.get_book(MagicMock())
            assert next(books)
    """
    found = converted(tmp_path, test_a=source)
    assert entries_at(found, "test_a", source) == {
        'tasks.add_task(client.get, "/")': "CV011",
        "books = services.get_book(MagicMock())": "CV022 CV050",
    }


CLIENTS_BEFORE = """
from __future__ import annotations
from collections.abc import Generator
import pytest
from fastapi import FastAPI
from fastapi import testclient
from fastapi.testclient import TestClient
from kwik.testing import IdentityAwareTestClient
import httpx

def kept(c: TestClient) -> httpx.Response: return c.get("/")
def both(c: TestClient | None): return c
def given(c: TestClient | None = None) -> TestClient: return c
def check(response: httpx.Response,
          other: httpx.Response) -> httpx.Response: return response
class TestIn:
    client: TestClient
    mine: TestClient
    @pytest.fixture(autouse=True)
    def setup(self, client: testclient.TestClient):
        self.client = client
        self.mine = TestClient(FastAPI())
        self.typed: TestClient = client
    def fetch(self) -> httpx.Response: return self.client.get("/")
    def test_a(self): check(self.fetch(), httpx.get("/"))
    def test_b(self):
        one: httpx.Response = IdentityAwareTestClient(self.client).get_as(None, "/")
def test_a(client: "TestClient"):
    c: TestClient = client
    given(c)
    both(client)
    kept(TestClient(FastAPI()))
def test_b(): both(TestClient(FastAPI()))
"""
CLIENTS_AFTER = """
from __future__ import annotations
from collections.abc import Generator
import pytest
from fastapi import FastAPI
from fastapi.testclient import TestClient
from kwik.testing import KwikClient
from kwik.testing import IdentityAwareTestClient
import httpx

def kept(c: TestClient) -> httpx.Response: return c.get("/")
def both(c: TestClient | None): return c
def given(c: KwikClient | None = None) -> KwikClient: return c
def check(response: httpx.Response,
          other: httpx.Response) -> httpx.Response: return response
class TestIn:
    client: KwikClient
    mine: TestClient
    @pytest.fixture(autouse=True)
    def setup(self, client: KwikClient):
        self.client = client
        self.mine = TestClient(FastAPI())
        self.typed: KwikClient = client
    async def fetch(self) -> httpx.Response: return await self.client.get("/")
    async def test_a(self): check(await self.fetch(), httpx.get("/"))
    async def test_b(self):
        one: httpx.Response = await IdentityAwareTestClient(self.client).get_as(None, "/")
def test_a(client: "KwikClient"):
    c: KwikClient = client
    given(c)
    both(client)
    kept(TestClient(FastAPI()))
def test_b(): both(TestClient(FastAPI()))
"""


def test_annotations_of_clients_and_responses(tmp_path: Path) -> None:
    """One changes when each value that it is about is kwik's client; those of a response are reported."""
    found = converted(tmp_path, test_a=CLIENTS_BEFORE)
    assert sorted(found.files["tests/test_a.py"].splitlines()) == sorted(CLIENTS_AFTER.lstrip().splitlines())
    lines = CLIENTS_BEFORE.lstrip().splitlines()
    assert [(entry.code, lines[entry.line - 1].strip()[:9]) for entry in found.entries if entry.code != "CV061"] == [
        ("CV056", "def check"),
        ("CV056", "other: ht"),
        ("CV056", "def fetch"),
        ("CV056", "one: http"),
    ]


def test_a_fixture_that_is_set_up_with_another_session(tmp_path: Path) -> None:
    """What a fixture is set up with is what the test around it sees, and not what other tests give that fixture."""
    own = """
        import pytest
        from kwik.testing.fixtures import rolled_back_session
        @pytest.fixture
        def session(engine):
            with rolled_back_session(engine) as s: yield s
    """
    shared = f"""{dedent(own)}
from app.services import add_book
pytest_plugins = ("kwik.testing.fixtures",)
@pytest.fixture
def make(admin_context): return lambda: add_book(admin_context)
@pytest.fixture
def given(admin_context): return admin_context
"""
    test = """
def test_a(make, given, request, admin_context):
    add_book(admin_context)
    assert request.getfixturevalue("{0}")
"""
    test = f"from app.services import add_book{test}"
    files = {"conftest": shared, "deep/conftest": own}
    others = {"test_a": test.format("make"), "deep/test_b": test.format("make"), "deep/test_c": test.format("given")}
    found = converted(tmp_path, **files, **others)
    assert "CV052" not in found.codes


def test_a_fixture_that_takes_the_place_of_the_one_it_requests(tmp_path: Path) -> None:
    """It is set up with that of kwik, which has to be awaited."""
    source = """
        import pytest
        @pytest.fixture
        def client(client):
            client.headers["X-Name"] = "a"
            return client
        def test_a(request, session):
            session.flush()
            assert request.getfixturevalue("client").get("/")
    """
    found = converted(tmp_path, test_a=source)
    line = 'assert request.getfixturevalue("client").get("/")'
    assert entries_at(found, "test_a", source)[line] == "CV052"


def test_fixtures_that_a_mark_names(tmp_path: Path) -> None:
    """One that gives a function is read as with a literal name: its call is awaited, and nothing is left to do."""
    source = """
        import pytest
        from app.services import add_book
        @pytest.fixture
        def make(admin_context):
            def _make(): return add_book(admin_context)
            return _make
        @pytest.mark.parametrize("name", ["make"])
        def test_a(request, session, name):
            session.flush()
            assert request.getfixturevalue(name)()
    """
    found = converted(tmp_path, test_a=source)
    assert entries_at(found, "test_a", source) == {}
    assert "assert await request.getfixturevalue(name)()" in found.files["tests/test_a.py"]


OWN_SESSION_IN_OVERRIDE = """def give():
        made = create_session(engine)
        yield made
        made.close()
    app.dependency_overrides[_get_session] = give"""
OVERRIDES = """
import pytest
from fastapi import FastAPI
from kwik.database import create_session
from kwik.dependencies import session as dependencies
from kwik.dependencies.session import _get_session
from sqlalchemy.orm import Session
app = FastAPI()
def own(): ...
def current(): ...
def giving(session):
    def override(): yield session
    return override
def giving_mock(session: "MagicMock"):
    def override(): yield session
    return override
@pytest.fixture
def either(session, sync_session, unknown):
    def override(): return session if unknown else sync_session
    return override
"""


@pytest.mark.parametrize(
    ("override", "is_reported"),
    [
        ("app.dependency_overrides[_get_session] = own", True),
        ("app.dependency_overrides[dependencies._get_session] = own", True),
        ("app.dependency_overrides = {_get_session: own}", True),
        ("app.dependency_overrides.update({_get_session: own})", True),
        ("app.dependency_overrides.setdefault(_get_session, own)", True),
        ("monkeypatch.setitem(app.dependency_overrides, _get_session, own)", True),
        # What takes its place has to go, so nothing else is said of it.
        ("app.dependency_overrides.setdefault(_get_session, unknown)", True),
        ("app.dependency_overrides[_get_session] = lambda: unknown", True),
        ("app.dependency_overrides[_get_session] = lambda: Session(bind=unknown)", True),
        ("app.dependency_overrides[_get_session] = lambda: sync_session", True),
        ("app.dependency_overrides[_get_session] = either", True),
        ("app.dependency_overrides[_get_session] = lambda: create_session(engine)", True),
        ("def give(): yield create_session(engine)\n    app.dependency_overrides[_get_session] = give", True),
        # It gives the session of the test, or another one that the conversion makes async.
        ("app.dependency_overrides[_get_session] = lambda: session", False),
        ("app.dependency_overrides = {_get_session: lambda: session}", False),
        ("app.dependency_overrides.update({_get_session: lambda: session})", False),
        ("monkeypatch.setitem(app.dependency_overrides, _get_session, lambda: session)", False),
        ("def give(): yield session\n    app.dependency_overrides[_get_session] = give", False),
        ("app.dependency_overrides[_get_session] = giving(session)", False),
        (OWN_SESSION_IN_OVERRIDE, False),
        ("app.dependency_overrides[current] = own", False),
        ("app.dependency_overrides.pop(_get_session)", False),
        ("app.dependency_overrides.clear()", False),
        ("monkeypatch.setitem(app.dependency_overrides, current, own)", False),
    ],
)
def test_overrides_of_the_session(tmp_path: Path, override: str, is_reported: bool) -> None:  # noqa: FBT001
    """An application has its own sessions in 2.0, on the connection of the test."""
    names = "session, sync_session, engine, monkeypatch, unknown, either"
    source = f"{OVERRIDES.lstrip()}def test_a({names}):\n    {override}\n"
    entries = [one for one in converted(tmp_path, test_a=source).entries if one.code == "CV055"]
    line = override.splitlines()[-1].strip()
    assert [source.splitlines()[one.line - 1].strip() for one in entries] == [line] * is_reported
    assert all("where `session` is the fixture of that name" in (one.fix or "") for one in entries)


OWN_DATABASE = """
from contextlib import contextmanager
from fastapi import APIRouter, Depends
from sqlalchemy import create_engine
from sqlalchemy.orm import Session, sessionmaker
engine = create_engine("x")
Own = sessionmaker(engine)
def get_db():
    db = Own()
    try:
        yield db
    finally:
        db.close()
def get_other():
    with Session(engine) as db:
        yield db
def get_limit(): return 3
router = APIRouter()
@router.get("/")
def titles(db=Depends(get_db), other=Depends(get_other), limit=Depends(get_limit)):
    return db.scalar("1"), other.scalar("1"), limit
"""
OWN_TEST = """
from unittest.mock import AsyncMock, MagicMock, patch
import pytest
from app import own
from app.own import get_db, get_limit, get_other
from fastapi import FastAPI
from sqlalchemy.orm import Session
app = FastAPI()
"""


@pytest.mark.parametrize(
    ("body", "name"),
    [
        ("app.dependency_overrides[get_db] = lambda: session", "get_db"),
        ("app.dependency_overrides[own.get_other] = lambda: session", "get_other"),
        ("monkeypatch.setitem(app.dependency_overrides, get_db, lambda: session)", "get_db"),
        ("app.dependency_overrides.update({get_db: lambda: session})", "get_db"),
        ("def give(): yield session\n    app.dependency_overrides[get_db] = give", "get_db"),
        ("monkeypatch.setattr(own, 'Own', lambda: session)", "Own"),
        ("monkeypatch.setattr('app.own.Own', lambda: session)", "Own"),
        ("with patch.object(own, 'Own', lambda: session): ...", "Own"),
        ("own.Own = lambda: session", "Own"),
        ("with patch('app.own.Own', return_value=session): ...", "Own"),
        ("with patch.object(own, 'Own', return_value=session): ...", "Own"),
        ("mocker.patch('app.own.Own', return_value=session)", "Own"),
        # a sync session, what is no session, and what stands for one
        ("app.dependency_overrides[get_db] = lambda: sync_session", None),
        ("app.dependency_overrides[get_db] = lambda: Session(bind=1)", None),
        ("app.dependency_overrides[get_db] = lambda: MagicMock()", None),
        ("app.dependency_overrides[get_limit] = lambda: 4", None),
        ("monkeypatch.setattr(own, 'Own', lambda: sync_session)", None),
        ("monkeypatch.setattr(own, 'engine', session)", None),
        ("with patch('app.own.Own', return_value=sync_session): ...", None),
        ("with patch('app.own.Own', return_value=MagicMock()): ...", None),
        ("with patch('app.own.get_limit', return_value=session): ...", None),
    ],
)
def test_an_async_session_in_the_place_of_a_sync_one(tmp_path: Path, body: str, name: str | None) -> None:
    """Code that stays sync gets it, and awaits nothing: the entry says so where the test gives it."""
    source = f"{OWN_TEST.lstrip()}def test_a(session, sync_session, monkeypatch, mocker):\n    {body}\n"
    found = converted_with(tmp_path, {"src/app/own.py": OWN_DATABASE}, source)
    line = body.splitlines()[-1].strip()
    given = [one for one in found.entries if one.code == "CV055"]
    assert [source.splitlines()[one.line - 1].strip() for one in given] == [line] * (name is not None)
    assert all(f"`app.own.{name}`" in one.message and "`sync_session`" in (one.fix or "") for one in given)
    # The function itself is the one to correct: that its session needs no change is not said.
    [own] = [one for one in found.entries if one.code == "CV021" and "`app.own.get_db`" in one.message]
    is_source = name == "get_db"
    assert (own.severity == "edit", "`tests.test_a.test_a` gives" in own.message) == (is_source, is_source)


OF_CONTEXT = f"""from kwik.crud import Context, crud_users
{OWN_DATABASE.partition("def get_limit")[0].lstrip()}
router = APIRouter()
def get_context(db=Depends(get_db)):
    return Context(session=db, user=None)
@router.get("/users")
def users(context=Depends(get_context)):
    return crud_users.get_by_email(email="a", context=context)
"""
OF_ROUTE = OF_CONTEXT.replace("context=Depends(get_context)", "db=Depends(get_db)").replace(
    "context=context", "context=Context(session=db, user=None)"
)
OVERRIDE = "app.dependency_overrides[get_db] = lambda: session"
TITLES = '@router.get("/titles")\ndef titles(db=Depends(get_db)):\n    return db.scalar("1")\n'


@pytest.mark.parametrize(
    ("own", "needing", "is_reported"),
    [
        (OF_CONTEXT, "get_context", False),
        (OF_CONTEXT.replace("def get_context", "async def get_context"), "get_context", False),
        (OF_ROUTE, "users", False),
        (
            OF_CONTEXT.replace("return Context", "return Own2").replace(
                "def get_c", "class Own2(Context): ...\ndef get_c"
            ),
            "get_context",
            False,
        ),
        (
            OF_CONTEXT.replace("def get_context(db=Depends(get_db))", "def get_context(db=Depends(same))").replace(
                "def get_context", "def same(db=Depends(get_db)): return db\ndef get_context"
            ),
            "get_context",
            False,
        ),
        (OF_CONTEXT.replace("    return Context", "    db.flush()\n    return Context"), "get_context", True),
        (OF_CONTEXT + TITLES, "get_context", True),
        (OF_ROUTE + TITLES, "users", True),
        (OF_ROUTE.replace("    return crud", "    db.scalar('1')\n    return crud"), "users", True),
        (
            OF_CONTEXT + "def same(db=Depends(get_db)): return db\n" + TITLES.replace("get_db", "same"),
            "get_context",
            True,
        ),
    ],
)
def test_an_async_session_in_the_place_of_that_of_a_context(
    tmp_path: Path,
    own: str,
    needing: str,
    is_reported: bool,  # noqa: FBT001
) -> None:
    """It is right for a ``Context``, which refuses ``sync_session``: only what else gets it has an entry."""
    source = f"{OWN_TEST.replace('get_limit, ', '')}def test_a(session):\n    {OVERRIDE}\n".lstrip()
    found = converted_with(tmp_path, {"src/app/own.py": own}, source)
    entries = [one for one in found.entries if one.code == "CV055"]
    assert len(entries) == is_reported
    assert all("create_async_session_factory" in (one.fix or "") for one in entries)
    # What gives the session is the one to correct, whether the test has an entry or not.
    [source_of] = [one for one in found.entries if one.code == "CV021" and "`app.own.get_db`" in one.message]
    assert (source_of.severity, f"`app.own.{needing}` needs an async one of it" in source_of.message) == ("edit", True)
    assert not [one for one in found.entries if "`sync_session`" in (one.fix or "")]


HANDED_ON = f"""import asyncio, logging, library
from contextvars import ContextVar
from functools import partial
from threading import Thread
from typing import cast
from fastapi import BackgroundTasks
from fastapi.concurrency import run_in_threadpool
from kwik.crud import AutoCRUD, Context, crud_users
from kwik.database import session_scope
{OWN_DATABASE.partition("def get_other")[0].lstrip()}
router, logger, current = APIRouter(), logging.getLogger(__name__), ContextVar("current")
def find(db, email): return db.scalar(email)
def log(db): db.execute("1")
def call(function, *args): return function(*args)
def load(): return current.get().scalar("1")
async def find_there(db): return await run_in_threadpool(find, db, "a")
class Repo:
    def __init__(self, db): self.db = db
    async def find(self): return await asyncio.to_thread(find, self.db, "a")
class Found(library.Found): ...
JOBS = {{"find": find}}
"""
GET_CONTEXT = "def get_context(db=Depends(get_db)): return Context(session=db, user=None)\n"
BY_CONTEXT = "return crud_users.get_by_email(email='a', context=Context(session=db, user=None))"


def entries_of_override(tmp_path: Path, own: str) -> tuple[list[str], str, str]:
    """Return the codes of an override of ``get_db``, with the severity and the fix of the entry of that function."""
    source = f"{OWN_TEST.replace('get_limit, get_other', 'get_db')}def test_a(session):\n    {OVERRIDE}\n".lstrip()
    found = converted_with(tmp_path, {"src/app/own.py": own}, source)
    [of_source] = [one for one in found.entries if one.code == "CV021" and "`app.own.get_db`" in one.message]
    return [one.code for one in found.entries if one.code == "CV055"], of_source.severity, of_source.fix or ""


@pytest.mark.parametrize(
    "body",
    [
        "return await run_in_threadpool(find, db, 'a')",
        "return await run_in_threadpool(find, email='a', db=db)",
        "return await run_in_threadpool(db.scalar, 'a')",
        "return await run_in_threadpool(partial(find, db), 'a')",
        "return await run_in_threadpool(find, *(db, 'a'))",
        "return await run_in_threadpool(find, **{'db': db, 'email': 'a'})",
        "return await asyncio.to_thread(find, db, 'a')",
        "return await asyncio.get_running_loop().run_in_executor(None, find, db, 'a')",
        "Thread(target=log, args=(db,)).start()",
        "tasks.add_task(log, db)",
        "tasks.add_task(log, db=db)",
        "current.set(db)\n    return load()",
        "return JOBS['find'](db, 'a')",
        "return library.find(db, 'a')",
        "return library.Found(db).find('a')",
        "return Found(db).find('a')",
        "return call(find, db, 'a')",
        "return await find_there(db)",
        "return await Repo(db).find()",
        "with db as one:\n        return one.scalar('1')",
        "with session_scope(session=db, commit=False) as one:\n        return one.scalar('1')",
        f"await run_in_threadpool(find, db, 'a')\n    {BY_CONTEXT}",
        "context = Context(session=db, user=None)\n    return context.session.scalar('1')",
    ],
)
def test_an_async_session_for_code_that_is_not_followed(tmp_path: Path, body: str) -> None:
    """What an ``async def`` route gives its session to may use it as a sync one: the override has its entry."""
    route = f"@router.get('/')\nasync def read(tasks: BackgroundTasks, db=Depends(get_db)):\n    {body}\n"
    codes, severity, fix = entries_of_override(tmp_path, HANDED_ON + route)
    assert (codes, severity) == (["CV055"], "edit")
    assert "needs no change" not in fix


@pytest.mark.parametrize(
    "asked",
    [
        "assert isinstance(db, object) and hasattr(db, 'scalar')",
        "db = cast(Session, db)",
        "logger.debug('with %s', db)",
        "logger.info('with it', extra={'db': db})",
        "logging.warning(f'with {db}')",
        "print(type(db), id(db), repr(db), len(db.new), db.is_active)",
        "db.add(1)",
        "tasks.add_task(db.close)",
    ],
)
def test_an_async_session_that_is_only_asked_about(tmp_path: Path, asked: str) -> None:
    """A question says nothing against an async session, nor does a task that is a method of it, which is awaited."""
    route = f"@router.get('/')\nasync def read(tasks: BackgroundTasks, db=Depends(get_db)):\n    {asked}\n"
    assert entries_of_override(tmp_path / "with", f"{HANDED_ON}{route}    {BY_CONTEXT}\n")[:2] == ([], "edit")
    codes, severity, fix = entries_of_override(tmp_path / "alone", HANDED_ON + route)
    assert (codes, severity, "needs no change" in fix) == ([], "review", True)


CRUD = """class Books(AutoCRUD):
    def title(self, *, context: Context): return context.session.scalar("1")
books = Books()
"""


@pytest.mark.parametrize(
    ("more", "used", "is_reported"),
    [
        ("", "context.session.scalar('1')", True),
        ("", "[one := context.session, one.scalar('1')]", True),
        ("def title(context): return context.session.scalar('1')\n", "title(context)", True),
        (CRUD, "books.title(context=context)", True),
        ("", "await run_in_threadpool(find, context.session, 'a')", True),
        ("def title(context): return context.session.scalar('1')\n", "await run_in_threadpool(title, context)", True),
        ("", "crud_users.get_by_email(email='a', context=context)", False),
        ("", "logger.debug('with %s', context.session)", False),
        ("", "context.session.add(1)", False),
    ],
)
def test_an_async_session_that_a_context_has(
    tmp_path: Path,
    more: str,
    used: str,
    is_reported: bool,  # noqa: FBT001
) -> None:
    """The session of a ``Context`` is that of the dependency, and may be used as a sync one like that."""
    route = f"@router.get('/')\nasync def read(context=Depends(get_context)):\n    return {used}\n"
    codes, severity, _ = entries_of_override(tmp_path, HANDED_ON + GET_CONTEXT + more + route)
    assert (codes, severity) == (["CV055"] * is_reported, "edit")


@pytest.mark.parametrize(
    "script",
    [
        "db = next(get_db())\n    db.scalar('1')",
        "for db in get_db():\n        db.scalar('1')",
        "made = get_db()\n    find(next(made), 'a')",
        "partial(find, next(get_db()))('a')",
        "Context(session=next(get_db()), user=None).session.scalar('1')",
        "Context(session=Own(), user=None).session.scalar('1')",
    ],
)
def test_an_override_does_not_reach_a_script(tmp_path: Path, script: str) -> None:
    """A script that calls the dependency itself has the sync session of that, whatever a test overrides."""
    own = f"{OF_CONTEXT}from functools import partial\ndef find(db, email): return db.scalar(email)\n"
    main = f"def main():\n    {script}\nif __name__ == '__main__':\n    main()\n"
    assert entries_of_override(tmp_path, own + main)[:2] == ([], "edit")


@pytest.mark.parametrize("body", ["own.Own = lambda: session", "with patch('app.own.Own', return_value=session): ..."])
def test_an_async_session_in_the_place_of_a_factory_for_a_context(tmp_path: Path, body: str) -> None:
    """The entry is right, and does not offer ``sync_session``, which the context refuses."""
    source = f"{OWN_TEST.replace('get_limit, ', '')}def test_a(session):\n    {body}\n".lstrip()
    [entry] = [
        one for one in converted_with(tmp_path, {"src/app/own.py": OF_CONTEXT}, source).entries if one.code == "CV055"
    ]
    assert "create_async_session_factory" in (entry.fix or "")
    assert "`sync_session`" not in (entry.fix or "")


@pytest.mark.parametrize(
    ("old", "new"),
    [
        ("sessionmaker(engine)", "async_sessionmaker(create_async_engine('x'))"),  # converted with what gets it
        ("def get_db():\n    db = Own()", "async def get_db():\n    db = AsyncSession(engine)"),
    ],
)
def test_an_async_session_in_the_place_of_an_async_one(tmp_path: Path, old: str, new: str) -> None:
    """It is right."""
    own = "from sqlalchemy.ext.asyncio import *\n" + OWN_DATABASE.lstrip().replace(old, new)
    source = f"{OWN_TEST.lstrip()}def test_a(session):\n    app.dependency_overrides[get_db] = lambda: session\n"
    found = converted_with(tmp_path, {"src/app/own.py": own}, source)
    assert not [one for one in found.entries if one.code == "CV055"]


SAME = """
import pytest
from fastapi import FastAPI
from fastapi.testclient import TestClient
pytest_plugins = ("kwik.testing.fixtures",)
@pytest.fixture
def make():
    def same(c): return c
    return same
@pytest.fixture
def also():
    def same(c): return c
    return same
@pytest.fixture
def own(): return TestClient(FastAPI())
"""


@pytest.mark.parametrize(
    ("first", "second", "is_awaited"),
    [
        ("make(client)", "make(client)", True),
        ("make(client)", "make(own)", False),
        ("make(own)", "make(client)", False),
        ("make(client)", "also(own)", False),
        ("also(own)", "make(client)", False),
        ("make(client)", "also(client)", True),
    ],
)
def test_a_name_that_gets_two_clients(tmp_path: Path, first: str, second: str, is_awaited: bool) -> None:  # noqa: FBT001
    """Its requests are awaited when both are kwik's, and it has an entry when one is a sync client."""
    get = "    assert api.get('/').json()\n"
    test = f"def test_a(client, make, also, own):\n    api = {first}\n{get}    api = {second}\n{get}"
    found = converted(tmp_path, conftest=SAME.lstrip(), test_a=test)
    assert found.files["tests/test_a.py"].count("await api.get('/')") == (2 if is_awaited else 0)
    assert ("CV061", "edit") in {(one.code, one.severity) for one in found.entries} or is_awaited


GIVE = "dependency_overrides[_get_session] = lambda: session"
LEFT_IN_CLIENT = f"""
from unittest.mock import AsyncMock, MagicMock, patch
import pytest
from app.main import app as served
from sqlalchemy.ext.asyncio import AsyncSession
{OVERRIDES}
@pytest.fixture
def own_app(kwik_app): return kwik_app.app
fake = MagicMock(spec=AsyncSession)
"""


@pytest.mark.parametrize(
    ("given", "is_reported"), [("kwik_app.app", True), ("it=client.app", True), ("served", True), ("app", False)]
)
def test_an_override_that_a_helper_leaves(tmp_path: Path, given: str, is_reported: bool) -> None:  # noqa: FBT001
    """It is on the application of the client when some test gives the helper that."""
    source = (
        f"{LEFT_IN_CLIENT.lstrip()}def use(session, it): it.{GIVE}\n"
        f"def test_a(client, kwik_app, session):\n    use(session, {given})\n    client.get('/')\n"
    )
    found = [one.code for one in converted(tmp_path, test_a=source).entries if one.code == "CV055"]
    assert found == ["CV055"] * is_reported


@pytest.mark.parametrize(
    ("body", "is_reported"),
    [
        (f"kwik_app.app.{GIVE}", True),
        (f"client.app.{GIVE}", True),
        (f"own_app.{GIVE}", True),
        (f"it = kwik_app.app\n    it.{GIVE}", True),
        ("kwik_app.app.dependency_overrides = {_get_session: lambda: session}", True),
        ("kwik_app.app.dependency_overrides.update({_get_session: lambda: session})", True),
        ("kwik_app.app.dependency_overrides[_get_session] = lambda: fake", True),
        # One that the tests do not make is that of the client, whatever name it has.
        (f"served.{GIVE}", True),
        (f"kwik_app.app.dependency_overrides.clear()\n    kwik_app.app.{GIVE}", True),
        (f"kwik_app.app.{GIVE}\n    app.dependency_overrides.clear()", True),
        # It is not on the application of the client, or it does not stay there.
        (f"app.{GIVE}", False),
        (f"served.{GIVE}\n    client.get('/')\n    served.dependency_overrides.clear()", False),
        (f"kwik_app.app.{GIVE}\n    kwik_app.app.dependency_overrides.clear()", False),
        (f"kwik_app.app.{GIVE}\n    kwik_app.app.dependency_overrides.pop(_get_session, None)", False),
        (f"kwik_app.app.{GIVE}\n    del kwik_app.app.dependency_overrides[_get_session]", False),
        (f"kwik_app.app.{GIVE}\n    kwik_app.app.dependency_overrides.pop(current)", True),
        ("monkeypatch.setitem(kwik_app.app.dependency_overrides, _get_session, lambda: session)", False),
        ("with patch.dict(kwik_app.app.dependency_overrides, {_get_session: lambda: session}): ...", False),
    ],
)
def test_an_override_that_is_left_in_the_client_of_kwik(tmp_path: Path, body: str, is_reported: bool) -> None:  # noqa: FBT001
    """That client refuses it in 2.0, also one that gives the right session."""
    header = LEFT_IN_CLIENT.lstrip()
    source = f"{header}def test_a(client, kwik_app, own_app, session, monkeypatch):\n    {body}\n    client.get('/')\n"
    found = [one for one in converted(tmp_path, test_a=source).entries if one.code == "CV055"]
    assert len(found) == is_reported
    assert all(("take it out again" in (one.fix or "")) == ("fake" in body) for one in found)


def test_an_override_that_is_undone_after_the_client(tmp_path: Path) -> None:
    """What pytest sets up first it takes down last: the client finds the override."""
    call = "monkeypatch.setitem(kwik_app.app.dependency_overrides, _get_session, lambda: session)"
    source = f"{LEFT_IN_CLIENT.lstrip()}def test_a(monkeypatch, client, kwik_app, session):\n    {call}\n"
    assert [one.code for one in converted(tmp_path, test_a=source).entries] == ["CV055"]


@pytest.mark.parametrize(
    ("override", "is_mock"),
    [
        ("lambda: MagicMock()", True),
        ("lambda: fake", True),
        ("give", True),
        ("giving(fake)", True),
        ("giving(MagicMock(spec=Session))", True),
        ("giving_mock(fake)", True),
        ("own", False),
    ],
)
def test_what_to_do_about_an_overridden_session(tmp_path: Path, override: str, is_mock: bool) -> None:  # noqa: FBT001
    """A mock is there to see what the application does with its session: without it the test shows nothing."""
    source = (
        f"from unittest.mock import MagicMock\n{OVERRIDES.lstrip()}def test_a():\n    fake = MagicMock(spec=Session)\n"
        f"    fake.commit.side_effect = print\n    def give(): yield fake\n"
        f"    app.dependency_overrides[_get_session] = {override}\n"
    )
    [entry] = converted(tmp_path, test_a=source).entries
    assert entry.code == "CV055"
    assert ("`MagicMock(spec=AsyncSession)`" in (entry.fix or "")) == is_mock
    assert ("remove it" in (entry.fix or "")) != is_mock
    assert ("`client` refuses an override that is left" in (entry.fix or "")) == is_mock


@pytest.mark.parametrize("override", ["overrides[_get_session] = override", "overrides = {_get_session: override}"])
def test_a_client_with_a_session_of_its_own_has_one_entry(tmp_path: Path, override: str) -> None:
    """What takes the place of ``client`` goes as a whole, with the override in it."""
    conftest = f"""
        import pytest
        from fastapi.testclient import TestClient
        from kwik.dependencies.session import _get_session
        pytest_plugins = ("kwik.testing.fixtures",)
        @pytest.fixture
        def client(kwik_app, session):
            def override(): yield session
            kwik_app.app.dependency_{override}
            with TestClient(kwik_app.app) as c:
                yield c
            kwik_app.app.dependency_overrides.clear()
    """
    test = "def test_a(client):\n    assert client.get('/').json()\n"
    found = converted(tmp_path, conftest=conftest, test_a=test)
    assert entries_at(found, "conftest", conftest) == {"with TestClient(kwik_app.app) as c:": "CV061"}
    assert found.codes == ["CV061"]
    assert found.files["tests/test_a.py"] == test


PLAIN = """
import pytest
from fastapi.testclient import TestClient
{0}
def client({1}):
    {2}
"""
RETURNS = "return TestClient(kwik_app.app)"


@pytest.mark.parametrize(
    ("conftest", "others"),
    [
        (PLAIN.format("@pytest.fixture(autouse=True)", "kwik_app", RETURNS), {}),
        (PLAIN.format("@pytest.fixture(params=[1])", "kwik_app", RETURNS), {}),
        (PLAIN.format("@pytest.fixture", "kwik_app, admin_user", RETURNS), {}),
        (PLAIN.format("@pytest.fixture", "kwik_app", "return TestClient(kwik_app.app, base_url='http://a')"), {}),
        (PLAIN.format("@pytest.fixture", "kwik_app", "return TestClient(kwik_app)"), {}),
        (PLAIN.format("@pytest.fixture", "kwik_app", "print(1)\n    return TestClient(kwik_app.app)"), {}),
        (PLAIN.format("@pytest.fixture", "own", "return TestClient(own.app)"), {}),
        (
            PLAIN.format("@pytest.fixture", "kwik_app", "with TestClient(kwik_app.app) as c:\n        yield kwik_app"),
            {},
        ),
        # It keeps what one test sets on it for the next, or code names it.
        (PLAIN.format("@pytest.fixture(scope='module')", "kwik_app", RETURNS), {}),
        (PLAIN.format("@pytest.fixture(scope='session')", "kwik_app", RETURNS), {}),
        (PLAIN.format("@pytest.fixture", "kwik_app", RETURNS), {"test_b": "from tests.conftest import client\n"}),
        # What would take its place is not kwik's.
        (
            PLAIN.format("@pytest.fixture", "kwik_app, admin_user", RETURNS),
            {
                "api/conftest": PLAIN.format("@pytest.fixture", "kwik_app", RETURNS),
                "api/test_c": "def test_c(client): ...\n",
            },
        ),
    ],
)
def test_client_fixtures_that_stay(tmp_path: Path, conftest: str, others: dict[str, str]) -> None:
    """One that does more than kwik's, or in another way, is reported and not touched."""
    conftest = f"{conftest.lstrip()}pytest_plugins = ('kwik.testing.fixtures',)\n"
    test = "def test_a(client):\n    assert client.get('/').json()\n"
    found = converted(tmp_path, conftest=conftest, test_a=test, **others)
    clients = [conftest, *(text for text in others.values() if "TestClient(" in text)]
    assert found.codes == ["CV061"] * len(clients)
    assert found.files["tests/conftest.py"] == conftest
    assert found.files["tests/test_a.py"] == test


def test_the_requests_are_uses_like_all_others(tmp_path: Path) -> None:
    """What the analysis promises of its tables holds with them."""
    files = {name: dedent(text).lstrip() for name, text in APP.items()}
    write_files(tmp_path, files | {"tests/test_a.py": "def test_a(client):\n    assert client.get('/').json()\n"})
    analysis = analyse_(tmp_path)
    check_invariants(analysis)
    assert "kwik.testing.KwikClient.get" in analysis.await_sites.values()


LEFT = "def test_a(session, client, book, monkeypatch):"
GIVE_MOCK = "services.add_book(MagicMock())"
SET_MOCK = "monkeypatch.setattr(services, 'add_book', MagicMock())"
NEW_CALLABLE = "patch.object(services, 'add_book', new_callable=MagicMock)"
OWN_SESSION = "s = create_session(create_engine(None))\n    s.flush()\n    total(s)\n    "


@pytest.mark.parametrize(
    ("body", "expected"),
    [
        # What the entry of the test says is all: to await its requests is a part of that.
        ("total(session)\n    client.get('/')", {LEFT: "CV054"}),
        ("total(session)\n    client.close()", {LEFT: "CV054"}),
        ("total(session)\n    with client: ...", {LEFT: "CV054"}),
        ("total(session)\n    STATE['client'] = client", {LEFT: "CV054"}),
        ("total(session)\n    found = client.get", {LEFT: "CV054"}),
        ("total(session)\n    client.get('/')\n    book.pages", {LEFT: "CV054"}),
        # To await what a mock is given to, or takes the place of, does not make that a coroutine of the mock.
        (f"total(session)\n    {GIVE_MOCK}", {LEFT: "CV054", GIVE_MOCK: "CV050"}),
        (f"total(session)\n    {SET_MOCK}", {LEFT: "CV054", SET_MOCK: "CV051"}),
        (f"total(session)\n    {NEW_CALLABLE}", {LEFT: "CV054", NEW_CALLABLE: "CV051"}),
        ("total(session)\n    total(MagicMock())", {LEFT: "CV054"}),
        (f"{OWN_SESSION}client.get('/')", {LEFT: "CV054"}),
        # A session of its own needs nothing, so what else is in the test has its entry.
        (f"{OWN_SESSION}client.close()", {"client.close()": "CV061"}),
        (f"{OWN_SESSION}STATE['client'] = client", {"STATE['client'] = client": "CV011"}),
        (f"{OWN_SESSION}{SET_MOCK}", {}),
        (f"{OWN_SESSION}{NEW_CALLABLE}", {}),
        (f"{OWN_SESSION}shelves.Service(MagicMock())", {}),
    ],
)
def test_a_test_of_sync_code_has_one_entry(tmp_path: Path, body: str, expected: dict[str, str]) -> None:
    """It is left as it is, and only its mocks have an entry of their own."""
    source = (
        "from unittest.mock import MagicMock, patch\nimport pytest\nfrom app import services, shelves\n"
        "from app.crud import crud_books\nfrom app.kept import total\nSTATE = {}\n"
        "from kwik.database import create_engine, create_session\n"
        "@pytest.fixture\ndef book(admin_context): return crud_books.create(obj_in=1, context=admin_context)\n"
        f"def test_a(session, client, book, monkeypatch):\n    {body}\n"
    )
    kept = "from sqlalchemy.orm import Session\ndef total(session: Session): return session.scalar(1)\n"
    files = {name: dedent(text).lstrip() for name, text in APP.items()}
    files["pyproject.toml"] = '[tool.kwik-migrate]\nkeep_sync = ["app.kept"]\n'
    files["src/app/shelves.py"] = SHELVES
    found = of_tests(convert_files(tmp_path, files | {"src/app/kept.py": kept, "tests/test_a.py": source}))
    assert entries_at(found, "test_a", source) == expected
    assert found.files["tests/test_a.py"].endswith(source.partition("def test_a")[2])


TASK_WITH_A_RUNNER = """
from celery import Celery
from app.crud import crud_books
from app.runner import runner
from kwik.crud import Context
queue = Celery("app")
async def _make_body(number):
    async with runner.transaction(commit=True) as session:
        return await crud_books.get(entity_id=number, context=Context(session=session))
@queue.task
def make(number): return runner.run(_make_body, number)
"""


def test_patched_names_that_a_module_of_tasks_had(tmp_path: Path) -> None:
    """The factories went when its tasks were split: one entry for a test says so, and none for what is there."""
    test = """
        from unittest.mock import patch
        def test_a():
            with patch("app.tasks.create_engine"), patch("app.tasks.create_session"): ...
        def test_b(): patch("app.tasks.crud_books", autospec=True)
        def test_c(): patch("app.tasks.create_session", create=True)
    """
    files = {
        "src/app/tasks.py": TASK_WITH_A_RUNNER,
        "src/app/runner.py": """
            from kwik.runner import AsyncRunner
            def make_settings(): return None
            runner = AsyncRunner(make_settings)
        """,
        "tests/test_a.py": test,
    }
    found = of_tests(convert_files(tmp_path, {name: dedent(text).lstrip() for name, text in (APP | files).items()}))
    assert entries_at(found, "test_a", test) == {
        'with patch("app.tasks.create_engine"), patch("app.tasks.create_session"): ...': "CV044"
    }


def test_a_client_of_a_class_of_its_own(tmp_path: Path) -> None:
    """It takes the place of kwik's as any other one that is made by hand."""
    source = """
        import pytest
        from fastapi.testclient import TestClient
        class Own(TestClient): ...
        class TestIn:
            @pytest.fixture
            def client(self, kwik_app): return Own(kwik_app.app)
            def test_a(self, client): assert client.get("/")
    """
    found = converted(tmp_path, test_a=source)
    assert entries_at(found, "test_a", source) == {"def client(self, kwik_app): return Own(kwik_app.app)": "CV061"}


def test_a_client_beside_that_of_kwik(tmp_path: Path) -> None:
    """One with another name has headers and cookies of its own: the entry says how to get such a client in 2.0."""
    source = """
        import pytest
        from fastapi.testclient import TestClient
        @pytest.fixture
        def plain(kwik_app):
            with TestClient(kwik_app.app) as c: yield c
        def test_a(plain): assert plain.get("/")
    """
    found = converted(tmp_path, test_a=source)
    [entry] = found.entries
    assert entry.code == "CV061"
    assert "client.sibling(client_address=" in (entry.fix or "")
    assert found.files["tests/test_a.py"] == dedent(source).lstrip()


def test_the_session_whose_queries_are_counted(tmp_path: Path) -> None:
    """The first parameter has another name in 2.0; a function of the tests with that of 1.x keeps it."""
    source = """
        from kwik import testing
        from kwik.testing import assert_max_queries as at_most
        def count(session, max_queries): ...
        def test_a(session, db):
            with at_most(session=session, max_queries=3): session.flush()
            with testing.assert_max_queries(max_queries=3, session=db) as seen: print(seen)
            with at_most(session, 3): count(session=session, max_queries=3)
    """
    found = converted(tmp_path, test_a=source)
    assert not found.entries
    changed = (
        dedent(source)
        .lstrip()
        .replace("def test_a", "async def test_a")
        .replace("session.flush", "await session.flush")
    )
    changed = changed.replace("at_most(session=", "at_most(target=").replace("session=db", "target=db")
    assert found.files["tests/test_a.py"] == changed


def test_the_function_that_counts_in_kwik_itself(tmp_path: Path) -> None:
    """Where kwik is converted, its own function has the name of its parameter until somebody changes it."""
    own = "from contextlib import contextmanager\n@contextmanager\n"
    own += "def assert_max_queries(session, max_queries): yield []\n"
    test = (
        "from kwik.testing.query_counting import assert_max_queries\n"
        "def test_a(session):\n    with assert_max_queries(session=session, max_queries=3): pass\n"
    )
    files = {"src/kwik/testing/query_counting.py": own, "tests/test_a.py": test}
    assert convert_files(tmp_path, files).files["tests/test_a.py"] == test


@pytest.mark.parametrize(
    ("made", "is_named"),
    [
        ("TestClient(kwik_app.app, raise_server_exceptions=False)", True),
        ("TestClient(client.app, 'http://a', False)", True),
        ("TestClient(FastAPI(), raise_server_exceptions=False)", True),
        ("TestClient(kwik_app.app, raise_server_exceptions=True)", False),
        ("TestClient(FastAPI())", False),
    ],
)
def test_a_client_that_gets_the_response_of_an_error(tmp_path: Path, made: str, *, is_named: bool) -> None:
    """The client of 2.0 raises what the application does, unless it is told not to: the entry says how."""
    source = (
        "from fastapi import FastAPI\nfrom fastapi.testclient import TestClient\n"
        f"def test_a(kwik_app, client, session):\n    assert {made}.get('/').status_code == 500\n"
    )
    [entry] = converted(tmp_path, test_a=source).entries
    assert entry.code == "CV061"
    assert ("`client.sibling(raise_server_exceptions=False)`" in (entry.fix or "")) == is_named


@pytest.mark.parametrize(
    ("made", "read", "is_reported"),
    [
        ("crud_books.create(obj_in=1, context=admin_context)", "one.pages", True),
        ("crud_books.create(obj_in=1, context=admin_context)", "one.blurb", True),
        ("crud_books.create(obj_in=1, context=admin_context)", "one.summary", True),
        ("crud_books.create(obj_in=1, context=admin_context)", "[one.pages for _ in one.pages]", True),
        ("crud_novels.get(entity_id=1, context=admin_context)", "one.pages", True),
        ("session.get(Book, 1)", "one.pages.append(1)", True),
        ("user_factory()", "one.roles", True),
        ("user_factory()", "one.permissions", True),
        ("role_factory()", "one.permissions", True),
        ("role_factory()", "one.user_count", True),
        ("role_factory()", "one.name", False),
        ("session.get(Book, 1); session.refresh(one, ['pages'])", "one.pages", True),
        ("session.get(Book, 1)", "session.refresh(one); one.pages", True),
        ("session.get(Book, 1)", "session.refresh(one, ['pages']); one.pages", False),
        # A column, what is loaded with the object, and an attribute of that name of another model.
        ("crud_books.create(obj_in=1, context=admin_context)", "one.title", False),
        ("crud_books.create(obj_in=1, context=admin_context)", "one.covers", False),
        ("crud_pages.create(obj_in=1, context=admin_context)", "one.pages", False),
        # No session holds these.
        ("regular_user", "one.roles", False),
        ("Book(title='a')", "one.pages", False),
        ("client.get('/')", "one.pages", False),
        ("make()", "one.pages", False),
    ],
)
def test_reads_after_a_request(tmp_path: Path, made: str, read: str, is_reported: bool) -> None:  # noqa: FBT001
    """A request unloads the relationships and deferred columns of what the session holds."""
    source = (
        "from app.crud import crud_books, crud_novels, crud_pages\nfrom app.models import Book\n"
        "def make(): return Book(title='a')\n"
        "def test_a(client, session, admin_context, user_factory, role_factory, regular_user):\n"
        f"    one = {made}\n    client.get('/')\n    {read}\n"
    )
    found = converted(tmp_path, test_a=source)
    assert entries_at(found, "test_a", source) == ({read: "CV053"} if is_reported else {})


@pytest.mark.parametrize("makes", ["Shop", "Page", "Book"])
@pytest.mark.parametrize(
    "given",
    [
        *("one = make(session)", "one, _ = make(session), 1", "one = again(session)"),
        *("one = room", "one, _ = pair", "one = own"),
    ],
)
def test_reads_after_a_request_when_the_project_is_converted_again(tmp_path: Path, makes: str, given: str) -> None:
    """An object that is none of the model, but has an attribute of that name, is what an ``await`` gives by then."""
    source = (
        "import pytest\nfrom dataclasses import dataclass\nfrom app.models import Book, Page\n"
        "from sqlalchemy.orm import Session\n@dataclass\nclass Shop:\n    pages: list\n"
        f"def make(session: Session) -> {makes}:\n    one = {makes}(pages=[])\n    session.add(one)\n"
        "    session.flush()\n    return one\ndef again(session: Session):\n    return make(session)\n"
        f"@pytest.fixture\ndef room(session: Session) -> {makes}: return make(session)\n"
        "@pytest.fixture\ndef own(session):\n    one = make(session)\n    yield one\n"
        "@pytest.fixture\ndef pair(session): return make(session), 1\n"
        f"def test_a(client, session, room, pair, own):\n    {given}\n    client.get('/')\n    one.pages\n"
    )
    first = converted(tmp_path / "one", test_a=source)
    second = of_tests(convert_files(tmp_path / "two", first.files))
    for found in (first, second):
        assert entries_at(found, "test_a", first.files["tests/test_a.py"]) == (
            {"one.pages": "CV053"} if makes == "Book" else {}
        )


def test_a_tuple_of_different_fixtures(tmp_path: Path) -> None:
    """Nothing is said of an object where one of the fixtures that may give it is not known."""
    base = """
        import pytest
        class Base:
            @pytest.fixture(autouse=True)
            def setup(self, client, pair):
                self.client = client
                self.one, _ = pair
    """
    test = """
        import pytest
        from app.crud import crud_books
        from tests.base import Base
        @pytest.fixture
        def pair(admin_context): return crud_books.create(obj_in=1, context=admin_context), 1
        class TestIn(Base):
            def test_a(self):
                self.client.get("/")
                assert self.one.pages
    """
    other = "from tests.base import Base\nclass TestOther(Base):\n    def test_b(self): assert self.one\n"
    assert "CV053" in converted(tmp_path / "one", base=base, test_a=test).codes
    assert "CV053" not in converted(tmp_path / "two", base=base, test_a=test, test_b=other).codes


CREATED = "crud_books.create(obj_in=1, context=admin_context)"
REFRESH = "session.refresh(self.one, ['pages'])"
GIVES = "\n        def give(): yield 1\n        "


@pytest.mark.parametrize(
    ("setup", "before", "read", "is_reported"),
    [
        # A tuple that is taken apart where it is written.
        ("...", "role, user = role_factory(), user_factory()", "user.roles", True),
        ("...", "[number, (one, _)] = 1, (user_factory(), 2)", "one.roles", True),
        ("...", "one, other = role_factory(), 1", "one.permissions", True),
        ("...", "one, other = regular_user, user_factory()", "one.roles", False),
        ("...", "first, *one = 1, user_factory()", "one.roles", False),
        ("...", "_, one, _ = *(1, regular_user), user_factory()", "one.roles", False),
        ("...", "one = user_factory(); one, _ = regular_user, 1", "one.roles", False),
        ("...", "...", "role, user = role_factory(), user_factory(); user.roles", False),
        # A fixture gives the tuple.
        ("...", "one, _ = pair", "one.pages", True),
        ("...", "_, (_, one) = nested", "one.pages", True),
        ("...", "_, one = pair", "one.pages", False),
        ("...", "...", "one, _ = pair; one.pages", True),
        ("...", "one, _ = pair", "one = regular_user; one.pages", False),
        ("self.one, self.number = pair", "...", "self.one.pages", True),
        # An attribute that another function sets.
        (f"self.one = {CREATED}", "...", "self.one.pages", True),
        (f"self.one, self.other = {CREATED}, 1", "...", "self.one.pages", True),
        (f"self.one = None; self.one = {CREATED}", "...", "self.one.pages", True),
        ("self.one = Book(title='a'); session.add(self.one)", "...", "self.one.pages", True),
        ("one = Book(title='a'); session.add(one); self.one = one", "...", "self.one.pages", True),
        (f"one, _ = {CREATED}, 1; self.one = one", "...", "self.one.pages", True),
        (f"self.one = {CREATED}", f"one = {CREATED}", "session.refresh(self.one, ['pages']); one.pages", True),
        (f"self.one = {CREATED}", "...", "session.refresh(one, ['pages']); self.one.pages", True),
        (f"self.one = {CREATED}", "...", "session.refresh(self.one, ['pages']); self.one.pages", False),
        (f"self.one = {CREATED}", "...", f"self.one = {CREATED}; self.one.title", False),
        (f"self.one = {CREATED}", "self.one = regular_user", "self.one.roles", False),
        ("self.one = Book(title='a')", "...", "self.one.pages", False),
        ("self.one = regular_user; self.one = user_factory()", "...", "self.one.roles", False),
        ("self.one = None", "...", "self.one.pages", False),
    ],
)
def test_reads_after_a_request_of_what_is_kept(
    tmp_path: Path,
    setup: str,
    before: str,
    read: str,
    is_reported: bool,  # noqa: FBT001
) -> None:
    """An object may be an item of a tuple, or in an attribute that ``setup`` gives it, for certain."""
    fixtures = "client, session, admin_context, user_factory, role_factory, regular_user"
    source = (
        "import pytest\nfrom app.crud import crud_books\nfrom app.models import Book\n"
        "class Base:\n    one: Book\n    @pytest.fixture(autouse=True)\n"
        f"    def setup(self, {fixtures}, pair): {setup}\n"
        f"@pytest.fixture\ndef pair(admin_context):\n    made = {CREATED}\n    yield made, 1\n"
        f"@pytest.fixture\ndef nested(admin_context): return 1, (2, {CREATED})\n"
        f"class TestIn(Base):\n    def test_a(self, {fixtures}, one, pair, nested):\n"
        f"        {before}\n        client.get('/')\n        {read}\n"
    )
    found = converted(tmp_path, test_a=source)
    assert entries_at(found, "test_a", source) == ({read: "CV053"} if is_reported else {})


MANY = 100
SECONDS = 6
"""The limit of CPU time for these tests: they take two, and more than ten when the fixture is read for each test."""


def test_many_tests_with_one_long_fixture(tmp_path: Path) -> None:
    """The requests of a fixture are looked for once, and not for each test that reads an object after them."""
    source = (
        "import pytest\nfrom app.crud import crud_books\n"
        f"@pytest.fixture\ndef book(admin_context): return {CREATED}\n"
        "@pytest.fixture\ndef shown(client, book):\n" + "    client.get('/')\n" * MANY
    ) + "".join(f"def test_{number}(book, shown):\n    assert book.pages\n" for number in range(MANY))
    start = time.process_time()
    found = converted(tmp_path, test_a=source)
    assert time.process_time() - start < SECONDS
    assert [entry.code for entry in found.entries] == ["CV053"] * MANY


LEVELS = 17
"""How many functions give two of what the one below gives: more than ten seconds when each call is read on its own."""


def test_many_functions_that_give_pairs(tmp_path: Path) -> None:
    """What a function gives is read once, and not for each call of it that leads there."""
    given = "".join(
        f"def pair_{n}(session):\n    return pair_{n - 1}(session), pair_{n - 1}(session)\n" for n in range(1, LEVELS)
    )
    source = (
        "from app.crud import crud_books\nfrom app.models import Book\nfrom sqlalchemy.orm import Session\n"
        "def pair_0(session: Session):\n    one = Book(title='a')\n    session.add(one)\n    session.flush()\n"
        f"    return one, 1\n{given}def test_a(session):\n    both = pair_{LEVELS - 1}(session)\n"
        "    session.expire_all()\n    assert both\n"
    )
    start = time.process_time()
    converted(tmp_path, test_a=source)
    assert time.process_time() - start < SECONDS


@pytest.mark.parametrize(
    ("setup", "needs", "read", "is_reported"),
    [
        (f"self.one = {CREATED}; client.get('/')", "session", "self.one.pages", True),
        (f"self.one = {CREATED}; self.response = client.get('/')", "session", "self.one.title", False),
        ("self.one = book; client.get('/')", "session", "self.one.pages", True),
        ("self.one, self.number = pair; client.get('/')", "session", "self.one.pages", True),
        (f"client.get('/'); self.one = {CREATED}", "session", "self.one.pages", False),
        (f"self.one = {CREATED}; yield; client.get('/')", "session", "self.one.pages", False),
        (f"{GIVES}self.one = {CREATED}; client.get('/'); yield", "session", "self.one.pages", True),
        (f"self.one = {CREATED}; client.get('/')", "session", f"{REFRESH}; self.one.pages", False),
        (f"self.one = {CREATED}; client.get('/')", "session", f"self.one = {CREATED}; self.one.title", False),
        # Another fixture sends the request, for an object that both get.
        ("...", "book, sent", "book.pages", True),
        ("...", "pair, sent_pair", "one, _ = pair; one.pages", True),
        ("...", "book", "book.pages", False),
        ("...", "book, sent_pair", "book.pages", False),
        ("...", "book, sent", "book = Book(title='a'); book.pages", False),
    ],
)
def test_reads_after_a_request_of_a_fixture(
    tmp_path: Path,
    setup: str,
    needs: str,
    read: str,
    is_reported: bool,  # noqa: FBT001
) -> None:
    """What a fixture of the test sends unloads the objects that are there then."""
    source = (
        "import pytest\nfrom app.crud import crud_books\nfrom app.models import Book\n"
        f"PAGES = Book.pages\n@pytest.fixture\ndef book(admin_context): return {CREATED}\n"
        f"@pytest.fixture\ndef pair(admin_context): return {CREATED}, 1\n"
        "@pytest.fixture\ndef sent(client, book): return client.get('/')\n"
        "@pytest.fixture\ndef sent_pair(client, pair): return client.get('/')\n"
        "class TestIn:\n    @pytest.fixture(autouse=True)\n"
        f"    def setup(self, client, session, admin_context{', book, pair' if 'client' in setup else ''}): {setup}\n"
        f"    def test_a(self, {needs}, admin_context):\n        {read}\n"
    )
    found = converted(tmp_path, test_a=source)
    codes = {code for code in entries_at(found, "test_a", source).values() if code == "CV053"}
    assert codes == ({"CV053"} if is_reported else set())


@pytest.mark.parametrize(
    ("lines", "code"),
    [
        ("session.expire(one)\nclient.get('/')\none.title", None),
        ("session.expire_all()\nassert send(client)\none.title", None),
        ("session.expire(one)\none.title", "CV037"),
        ("client.get('/')\nsession.expire(one)\none.title", "CV037"),
        ("session.expire(one)\none.title; client.get('/')", "CV037"),
        ("session.expire(one)\nmake(lambda: client.get('/'))\none.title", "CV037"),
        # What a request does not load again.
        ("session.expire(one)\nclient.get('/')\none.pages", "CV053"),
        ("session.expire(given)\nclient.get('/')\ngiven.pages", "CV037"),
    ],
)
def test_reads_of_what_was_expired_before_a_request(tmp_path: Path, lines: str, code: str | None) -> None:
    """The client reads the columns again of what the session holds."""
    source = (
        "from app.crud import crud_books\nfrom app.models import Book\ndef send(c): return c.get('/')\n"
        "def test_a(client, session, admin_context, given: Book, make):\n"
        f"    one = {CREATED}\n{indent(lines, '    ')}\n"
    )
    found = converted(tmp_path, test_a=source)
    in_lambda = {line: "CV030" for line in lines.splitlines() if "lambda" in line}
    assert entries_at(found, "test_a", source) == in_lambda | ({} if code is None else {lines.splitlines()[-1]: code})


def test_how_to_load_what_a_request_unloads(tmp_path: Path) -> None:
    """A property of kwik is no attribute that `refresh` can load: it reads two relationships."""
    source = """
        def test_a(client, user_factory, role_factory):
            user = user_factory()
            role = role_factory()
            client.get("/")
            assert user.permissions
            assert role.permissions
    """
    found = converted(tmp_path, test_a=source)
    assert [(entry.fix or "").split("`")[1] for entry in found.entries] == [
        "await crud_users.get_permissions(user=user, context=...)",
        'await session.refresh(role, ["permissions"])',
    ]


def test_a_relationship_that_is_read_with_a_query(tmp_path: Path) -> None:
    """A request unloads nothing of it: the finding is that of the attribute, as anywhere else."""
    source = (
        "from app.crud import crud_books\ndef test_a(client, admin_context):\n"
        "    one = crud_books.create(obj_in=1, context=admin_context)\n    client.get('/')\n    one.drafts\n"
    )
    assert entries_at(converted(tmp_path, test_a=source), "test_a", source) == {"one.drafts": "CV045"}


def test_the_tables_of_the_client() -> None:
    """They are what the clients of both versions have, and for the one of users what the API table says."""
    methods = {name for name in dir(TestClient) if not name.startswith("_") and callable(getattr(TestClient, name))}
    coroutines = {name for name in methods if inspect.iscoroutinefunction(getattr(httpx2.AsyncClient, name, None))}
    assert coroutines == names.CLIENT_COROUTINES
    members = {name for name in dir(TestClient(FastAPI())) if not name.startswith("_")}
    lacking = members - {*dir(httpx2.AsyncClient()), "app"}
    assert lacking | {"stream", "backend"} == names.CLIENT_WITHOUT
    as_a_user = {
        name.removeprefix(f"{names.IDENTITY_CLIENT}.")
        for name, symbol in Manifest.load().symbols.items()
        if name.startswith(f"{names.IDENTITY_CLIENT}.") and symbol.fate == "coroutine"
    }
    assert {name for name in as_a_user if not name.endswith(AS_A_USER)} == {"token_for"}


@pytest.mark.parametrize(
    ("before", "code"),
    [
        ("send(client)", "CV053"),
        ("send_twice(client)", "CV053"),
        ("fetch('/')", "CV053"),
        ("api.send()", "CV053"),
        ("[client.get(path) for path in ('/', '/a')]", "CV053"),
        ("only_reads(client)", "CV045"),
        ("make = lambda: client.get('/')", "CV045"),
    ],
)
def test_reads_after_a_request_of_a_helper(tmp_path: Path, before: str, code: str) -> None:
    """A call that leads to a request is one; without a request, the object was never loaded with the attribute."""
    source = (
        "import pytest\nfrom app.crud import crud_books\ndef send(c): return c.get('/')\n"
        "def send_twice(c): return send(c), send(c)\ndef only_reads(c): return c.headers\n"
        "class Api:\n    def __init__(self, c): self.c = c\n    def send(self): return send_twice(self.c)\n"
        "@pytest.fixture\ndef api(client): return Api(client)\n@pytest.fixture\ndef fetch(client):\n"
        "    def _fetch(path): return client.get(path)\n    return _fetch\n"
        "def test_a(client, admin_context, api, fetch):\n"
        "    one = crud_books.create(obj_in=1, context=admin_context)\n"
        f"    {before}\n    assert one.pages\n"
    )
    found = converted(tmp_path, test_a=source)
    in_lambda = {before: "CV030"} if "lambda" in before else {}
    assert entries_at(found, "test_a", source) == in_lambda | {"assert one.pages": code}


def test_client_fixtures_at_several_levels(tmp_path: Path) -> None:
    """All of them go when each does no more than kwik's."""
    plain = PLAIN.format("@pytest.fixture", "kwik_app", RETURNS)
    plugins = "pytest_plugins = ('kwik.testing.fixtures',)\n"
    test = "def test_a(client): client.get('/')\n"
    late = "def test_c(request, session):\n    session.flush()\n    request.getfixturevalue('client')\n"
    files = {"api/conftest": plain, "api/test_a": test, "test_b": f"{plain}{test}", "test_c": late}
    found = converted(tmp_path, conftest=f"{plain.lstrip()}{plugins}", **files)
    assert found.codes == ["CV052"]
    assert found.files["tests/conftest.py"].strip() == plugins.strip()
    assert "async def test_a(client): await client.get('/')\n" in found.files["tests/api/test_a.py"]
    assert found.files["tests/test_b.py"].strip() == "async def test_a(client): await client.get('/')"


def test_a_client_fixture_without_those_of_kwik(tmp_path: Path) -> None:
    """There is no client of kwik to take its place."""
    source = """
        import pytest
        from fastapi.testclient import TestClient
        from kwik.applications import Kwik
        @pytest.fixture
        def kwik_app(): return Kwik()
        @pytest.fixture
        def client(kwik_app): return TestClient(kwik_app.app)
        @pytest.fixture
        def http(kwik_app): return TestClient(kwik_app.app)
        def test_a(client, http): assert http.get("/") and client.get("/")
    """
    found = converted(tmp_path, conftest="", test_a=source)
    assert found.codes == ["CV061", "CV061"]
    assert found.files["tests/test_a.py"] == dedent(source).lstrip()
