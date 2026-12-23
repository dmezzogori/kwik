"""
Tests with clients, tasks and mocks, converted and then run by pytest.

What they import stands for kwik and the libraries under it, of 1.x and of 2.0, as in the random projects of fixtures.
Each test passes as it is written, with 1.x. Once it is converted it runs with 2.0, where a coroutine that nothing
awaits is an error: a test without an entry has to pass, and one that has to be edited fails until its advice is
followed.
"""

from pathlib import Path
from textwrap import dedent

import pytest

from .snippets import convert_files
from .test_tests_graph import of_tests
from .test_tests_graph_random import CONFIG, libraries, node_id, run

# -- what the projects import: ``{A}`` is ``async `` and ``{W}`` is ``await `` in 2.0, and nothing in 1.x -------------

LIBRARIES = {
    "fastapi/__init__.py": """
        class APIRouter:
            def __init__(self): self.routes = {}
            def get(self, path): return self._route("GET", path)
            def post(self, path): return self._route("POST", path)
            def _route(self, method, path):
                def add(function):
                    self.routes[method, path] = function
                    return function
                return add
        class _State: ...
        class FastAPI(APIRouter):
            def __init__(self):
                super().__init__()
                self.dependency_overrides, self.state = {}, _State()
            def include_router(self, router): self.routes.update(router.routes)
        def Depends(function): return function
    """,
    "fastapi/testclient.py": """
        from kwik._http import answer
        class TestClient:
            def __init__(self, app, raise_server_exceptions=True): self.app, self.headers = app, {}
            def __enter__(self): return self
            def __exit__(self, *_): ...
            def request(self, method, url, **_): return answer(self.app, method, url, self.headers)
            def get(self, url, **_): return self.request("GET", url)
            def post(self, url, **_): return self.request("POST", url)
            def close(self): ...
    """,
    "httpx.py": "class Response: ...\n",
    "httpx2.py": "class Response: ...\n",
    "celery.py": """
        class Task:
            def __init__(self, function): self.function = function
            def __call__(self, *args): return self.function(*args)
            run = __call__
            def apply(self, args=()): return Result(self.function(*args))
        class Result:
            def __init__(self, value): self.value = value
            def get(self): return self.value
        class Celery:
            def __init__(self, name): ...
            def task(self, function): return Task(function)
    """,
    "kwik/_http.py": """
        import inspect
        from kwik.dependencies.session import _get_session
        class Response:
            def __init__(self, status_code, data): self.status_code, self._data = status_code, data
            def json(self): return self._data
        def session_of(app):
            override = app.dependency_overrides.get(_get_session)
            if override is None: return app.state.SessionLocal()
            given = override()
            return next(given) if inspect.isgenerator(given) else given
        def given_to(route, app, session):
            # The session, or what a dependency or its override gives.
            defaults = [one.default for one in inspect.signature(route).parameters.values()]
            found = [app.dependency_overrides.get(one, one) for one in defaults]
            return [session() if one is inspect.Parameter.empty else one() for one in found]
        def answer(app, method, url, headers):
            route = app.routes.get((method, url))
            if route is None: return Response(404, None)
            result = route(*given_to(route, app, lambda: session_of(app)))
            assert not inspect.iscoroutine(result), "a sync client ran an async route"
            return Response(200, headers.get("X-Name", result))
    """,
    "kwik/applications.py": """
        from fastapi import FastAPI
        class Kwik:
            def __init__(self, api_router, settings=None):
                self.app = FastAPI()
                self.app.include_router(api_router)
    """,
    "kwik/dependencies/__init__.py": "from sqlalchemy import _async, _sync\nSession = object\n",
    "kwik/dependencies/session.py": "def _get_session(): ...\n",
    "kwik/runner.py": """
        import asyncio, contextlib, contextvars
        from kwik.database import create_async_engine, create_async_session
        current = contextvars.ContextVar("session", default=None)
        class AsyncRunner:
            def __init__(self, settings_factory): self.is_running = False
            def run(self, function, *args):
                try: asyncio.get_running_loop()
                except RuntimeError: pass
                else: raise RuntimeError("a loop runs already")
                self.is_running = True
                try: return asyncio.run(function(*args))
                finally: self.is_running = False
            @contextlib.asynccontextmanager
            async def transaction(self, *, commit=True):
                session = current.get()
                if session is None and not self.is_running: raise RuntimeError("outside run")
                yield session or create_async_session(create_async_engine(None))
    """,
}
OF_1 = {
    "kwik/testing/__init__.py": """
        class IdentityAwareTestClient:
            def __init__(self, client, settings=None): self._client = client
            def token_for(self, user): return "token"
            def get_as(self, user, url): return self._client.get(url)
            def clear_token_cache(self): ...
    """,
    "kwik/testing/_client.py": """
        import pytest
        from fastapi.testclient import TestClient
        @pytest.fixture
        def client(kwik_app, session):
            kwik_app.app.state.SessionLocal = lambda: session
            yield TestClient(kwik_app.app)
    """,
}
OF_2 = {
    "kwik/testing/__init__.py": """
        import asyncio, inspect
        from kwik._http import Response, given_to
        class KwikClient:
            def __init__(self, app): self.app, self.headers, self.is_busy = app, {}, False
            def sibling(self, *, client_address): return type(self)(self.app)
            async def request(self, method, url, **_):
                assert not self.is_busy, "the requests of a client overlap"
                self.is_busy = True
                await asyncio.sleep(0)
                route = self.app.routes.get((method, url))
                session = self.app.state.SessionLocal() if hasattr(self.app.state, "SessionLocal") else None
                result = None
                if route is not None:
                    given = given_to(route, self.app, lambda: session)
                    result = route(*[await one if inspect.isawaitable(one) else one for one in given])
                    if inspect.isawaitable(result): result = await result
                for one in getattr(session, "held", ()): one.loaded = set()
                self.is_busy = False
                return Response(404 if route is None else 200, self.headers.get("X-Name", result))
            async def get(self, url, **_): return await self.request("GET", url)
            async def post(self, url, **_): return await self.request("POST", url)
        class IdentityAwareTestClient:
            def __init__(self, client, settings=None): self._client = client
            async def token_for(self, user): return "token"
            async def get_as(self, user, url): return await self._client.get(url)
            def clear_token_cache(self): ...
    """,
    "kwik/testing/_client.py": """
        import pytest
        from kwik.runner import current
        from kwik.testing import KwikClient
        class _Concurrent(KwikClient):
            is_busy = property(lambda self: False, lambda self, value: None)
        @pytest.fixture
        async def client(kwik_app, session):
            kwik_app.app.state.SessionLocal = lambda: session
            yield KwikClient(kwik_app.app)
        @pytest.fixture
        async def concurrent_client(kwik_app): yield _Concurrent(kwik_app.app)
        @pytest.fixture
        def task_runner(session):
            token = current.set(session)
            yield
            current.reset(token)
    """,
}
FIXTURES = """
import pytest
@pytest.fixture
def sync_session(): return _sync.Session(_sync.Engine())
from kwik.applications import Kwik
from kwik.testing._client import *
from fastapi import APIRouter
@pytest.fixture(scope='session')
def kwik_app(settings): return Kwik(APIRouter(), settings=settings)
"""
"""What is added to the fixtures of kwik."""
MODELS = """
class Mapped:
    def __class_getitem__(cls, _): return cls
class relationship:
    def __init__(self, deferred=False, **_): ...
    def __set_name__(self, _, name): self.name = name
    def __get__(self, one, _):
        if one is None: return self
        if {kind} and self.name not in vars(one).setdefault('loaded', {self.name}):
            raise RuntimeError(f'{self.name} is not loaded')
        return []
mapped_column = relationship
"""
SCOPE = """
import contextlib
@contextlib.contextmanager
def session_scope(*, session, commit): yield session
"""
HELD = """
_add = Session.add
def add(self, one):
    self.held = [*getattr(self, 'held', []), one]
    _add(self, one)
{A}def refresh(self, one, attribute_names=()):
    one.loaded = {*getattr(one, 'loaded', ()), *attribute_names}
Session.add, Session.refresh = add, refresh
"""


def write_libraries(root: Path, *, is_async: bool) -> Path:
    """Write what stands for kwik, SQLAlchemy, FastAPI, Celery and the clients, of 2.0 or of 1.x."""
    libraries(root, is_async=is_async)
    files = LIBRARIES | (OF_2 if is_async else OF_1)
    more = {"sqlalchemy/orm.py": MODELS.replace("{kind}", str(is_async)), "kwik/testing/fixtures.py": FIXTURES}
    more["kwik/database.py"] = SCOPE
    more |= {"sqlalchemy/_sync.py": HELD.replace("{A}", ""), "sqlalchemy/_async.py": HELD.replace("{A}", "async ")}
    for name, text in files.items():
        path = root / name
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(dedent(text), encoding="utf-8")
    for name, text in more.items():
        path = root / name
        path.write_text(path.read_text(encoding="utf-8") + text, encoding="utf-8")
    return root


APP = {
    "pyproject.toml": '[tool.kwik-migrate]\nrunner = "app.runner:runner"\n',
    "pytest.ini": CONFIG,
    "src/app/models.py": """
        from kwik.models import Base
        from sqlalchemy.orm import Mapped, mapped_column, relationship
        class Book(Base):
            title: Mapped[str]
            blurb: Mapped[str] = mapped_column(deferred=True)
            pages: Mapped[list] = relationship()
    """,
    "src/app/crud.py": """
        from kwik.crud import AutoCRUD, UserCtx
        from app.models import Book
        class BooksCRUD(AutoCRUD[UserCtx, Book, Book, Book, int]): list_allowed_fields = set()
        crud_books = BooksCRUD()
    """,
    "src/app/services.py": """
        import functools
        from app.crud import crud_books
        from app.models import Book
        from kwik.database import create_engine, create_session
        from sqlalchemy.orm import Session
        class Mailer:
            def send(self, context): return crud_books.create(obj_in=Book(), context=context)
            def name(self): return "mailer"
        mailer = Mailer()
        def add_book(context): return crud_books.create(obj_in=Book(), context=context)
        def notify(context): return mailer.send(context)
        def count(session: Session): return session.scalar(1)
        def one(): return 1
        def two(): return one() + 1
        def open_session(): return create_session(create_engine(None))
        def retry(function):
            @functools.wraps(function)
            def wrapper(*args): return function(*args)
            return wrapper
        @retry
        def load(context): return crud_books.create(obj_in=Book(), context=context)
        def use(context): return load(context)
        def deliver(by: Mailer, context): return by.send(context)
        class Sender:
            def __init__(self, by: Mailer): self.by = by
            def run(self): return deliver(self.by, None)
    """,
    "src/app/api.py": """
        from fastapi import APIRouter, Depends
        from kwik.dependencies import Session
        from app.services import Mailer
        router = APIRouter()
        def get_mailer() -> Mailer: return Mailer()
        @router.get("/send")
        def send(by: Mailer = Depends(get_mailer)): return by.send(None)
        @router.get("/count")
        def count(session: Session): return session.scalar(1)
        @router.get("/")
        def index(): return "index"
        @router.post("/")
        def change(): return "changed"
    """,
    "src/app/runner.py": """
        from kwik.runner import AsyncRunner
        def make_settings(): return None
        runner = AsyncRunner(make_settings)
    """,
    "src/app/tasks.py": """
        from celery import Celery
        from kwik.crud import Context
        from kwik.database import create_engine, create_session, session_scope
        from app.crud import crud_books
        from app.models import Book
        from app.runner import make_settings
        queue, own_settings = Celery("app"), make_settings()
        @queue.task
        def make(number):
            engine = create_engine(make_settings())
            s = create_session(engine)
            with session_scope(session=s, commit=True) as session:
                crud_books.create(obj_in=Book(), context=Context(session=session))
                return number
    """,
    "tests/conftest.py": """
        import pytest
        from app.api import router
        from kwik.applications import Kwik
        pytest_plugins = ("kwik.testing.fixtures",)
        @pytest.fixture(scope="session")
        def kwik_app(settings): return Kwik(router, settings=settings)
    """,
}


def check(
    tmp_path: Path, files: dict[str, str], broken: dict[str, str], fixes: dict[str, str], *others: str
) -> dict[str, str]:
    """
    Run a project before and after its conversion, and once more with what the entries say done by hand.

    ``broken`` has the tests that have to be edited, each with its codes, or none when the entry of another test is
    about the same thing: these fail once converted, and all others pass. ``fixes`` has the edits, as text to find in
    the converted tests and what takes its place; the project is converted again after them. ``others`` has the codes of
    the other entries, for what may still work. With the edited tests in the place of those that were written, the first
    conversion gives no other entry for a mock. Return the files of that conversion.
    """
    project = tmp_path / "project"
    files = {name: dedent(text) for name, text in (APP | files).items()}
    old, new = (write_libraries(tmp_path / name, is_async=name == "two") for name in ("one", "two"))
    for name, text in files.items():
        path = project / name
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(text, encoding="utf-8")
    before, said = run(project, old)
    assert before, said
    assert all(before.values()), said
    ids = [node_id(name) for name in before if name.rpartition(".")[2] in broken]
    assert len(ids) == len(broken)

    result = of_tests(convert_files(project, files))
    found = "".join(f"{entry.path}:{entry.line} {entry.code} {entry.message}\n" for entry in result.entries)
    # What a test leaves behind is found when another one runs, so those that have to be edited run apart.
    after, said = run(project, new, *(f"--deselect={one}" for one in ids))
    assert (len(after), all(after.values())) == (len(before) - len(ids), True), said + found
    failed, said = run(project, new, *ids) if ids else ({}, "")
    assert not any(failed.values()), said + found
    # The application of the tests takes the place of that of kwik, which is reported in every project.
    assert sorted(result.codes) == sorted([*" ".join(broken.values()).split(), *others, "CV082"]), found
    unused = set(fixes)
    for name, text in result.files.items():
        for old_text, new_text in fixes.items() if name.startswith("tests/") else ():
            if old_text in text:
                unused.discard(old_text)
                text = text.replace(old_text, new_text)  # noqa: PLW2901
                (project / name).write_text(text, encoding="utf-8")
    assert not unused
    edited = {name: (project / name).read_text(encoding="utf-8") for name in files}
    convert_files(project, edited)
    # A second conversion reads only what is new in the application, so this one gets that as it was written.
    mixed = {name: edited[name] if name.startswith("tests/") else files[name] for name in files}
    again = of_tests(convert_files(tmp_path / "again", mixed))
    found = "".join(f"{entry.path}:{entry.line} {entry.code} {entry.message}\n" for entry in again.entries)
    of_mocks = {"CV050", "CV051"}
    assert [code for code in again.codes if code in of_mocks] == [code for code in others if code in of_mocks], found
    fixed, said = run(project, new)
    assert all(fixed.values()), said
    return result.files


def test_requests_of_the_client(tmp_path: Path) -> None:
    """Whatever leads to kwik's client, its requests are awaited, and no other ones."""
    out = check(
        tmp_path,
        {
            "tests/test_a.py": """
                import pytest
                from fastapi import FastAPI
                from fastapi.testclient import TestClient
                from kwik.testing import IdentityAwareTestClient

                @pytest.fixture
                def identity(client): return IdentityAwareTestClient(client)
                @pytest.fixture
                def ready(client):
                    assert client.post("/").json() == "changed"
                    yield
                    client.get("/")
                @pytest.fixture
                def fetch(client):
                    def _fetch(path): return client.get(path)
                    return _fetch
                def status(c, path="/"): return c.get(path).status_code
                def read(ident): return ident.get_as(None, "/").json()
                def entered(c: TestClient) -> TestClient:
                    c.headers["X-Name"] = "entered"
                    return c
                class Api:
                    def __init__(self, client): self.client = client
                    def index(self): return self.client.get("/").json()

                def test_status(client): assert client.get("/").status_code == 200
                def test_twice(client):
                    assert [client.get(path).json() for path in ("/", "/count")] == ["index", 1]
                def test_method(client): assert client.request("POST", "/").json() == "changed"
                def test_helper(client): assert status(client) == 200 and status(client, "/no") == 404
                def test_given_back(client): assert entered(client).get("/").json() == "entered"
                def test_variable(client):
                    c = client
                    response = c.get("/")
                    assert response.json() == "index"
                def test_object(client): assert Api(client).index() == "index"
                def test_setup(ready): ...
                def test_factory(fetch): assert fetch("/").json() == "index"
                def test_identity(identity):
                    assert identity.get_as(None, "/").json() == "index"
                    assert identity.token_for(None) == "token"
                    identity.clear_token_cache()
                def test_identity_helper(client): assert read(IdentityAwareTestClient(client)) == "index"
                def test_by_name(request): assert request.getfixturevalue("client").headers == {}
                def test_a_dictionary(): assert {"/": 1}.get("/") == 1
                @pytest.mark.parametrize("method", ["get", "post"])
                def test_method_by_name(client, method): assert getattr(client, method)("/").status_code == 200
                @pytest.mark.parametrize("method", ["get_as"])
                def test_method_of_a_user(identity, method):
                    assert getattr(identity, method)(None, "/").json() == "index"
                class TestIn:
                    @pytest.fixture(autouse=True)
                    def setup(self, client): self.client = client
                    def test_in_class(self): assert self.client.get("/").json() == "index"
                    def fetch(self): return self.client.get("/count")
                    def test_through_method(self): assert self.fetch().json() == 1
            """
        },
        {},
        {},
    )
    assert "async def test_a_dictionary" not in out["tests/test_a.py"]
    assert "async def test_by_name" not in out["tests/test_a.py"]


def test_clients_that_need_an_edit(tmp_path: Path) -> None:
    """What kwik's client cannot do is reported where it is done, once."""
    check(
        tmp_path,
        {
            "tests/test_a.py": """
                import asyncio
                from concurrent.futures import ThreadPoolExecutor
                from threading import Thread
                from kwik.testing import IdentityAwareTestClient

                def test_threads(client):
                    with ThreadPoolExecutor() as pool:
                        found = [pool.submit(client.get, "/") for _ in range(2)]
                    assert [one.result().json() for one in found] == ["index", "index"]
                def test_threads_of_a_function(client):
                    found = []
                    def fetch(): found.append(client.get("/").json())
                    threads = [Thread(target=fetch) for _ in range(2)]
                    for one in threads: one.start()
                    for one in threads: one.join()
                    assert found == ["index", "index"]
                def test_entered(client):
                    with client as c:
                        assert c.get("/").json() == "index"
                def test_named(client):
                    fetch = client.get
                    assert fetch("/").json() == "index"
                def test_item(client):
                    for c in [client]:
                        assert c.get("/").json() == "index"
                def test_methods_of_a_user(client):
                    identity = IdentityAwareTestClient(client)
                    for call in [identity.get_as]:
                        assert call(None, "/").json() == "index"
            """
        },
        {
            "test_threads": "CV061",
            "test_threads_of_a_function": "CV061",
            "test_entered": "CV061",
            "test_named": "CV011",
            "test_item": "CV011",
            "test_methods_of_a_user": "CV011",
        },
        {
            """def test_threads(client):
    with ThreadPoolExecutor() as pool:
        found = [pool.submit(client.get, "/") for _ in range(2)]
    assert [one.result().json() for one in found]""": """async def test_threads(concurrent_client):
    found = await asyncio.gather(*(concurrent_client.get("/") for _ in range(2)))
    assert [one.json() for one in found]""",
            "def test_threads_of_a_function(client)": "async def test_threads_of_a_function(client)",
            """    def fetch(): found.append(client.get("/").json())
    threads = [Thread(target=fetch) for _ in range(2)]
    for one in threads: one.start()
    for one in threads: one.join()
""": """    async def fetch(): found.append((await client.get("/")).json())
    for _ in range(2): await fetch()
""",
            """async def test_entered(client):
    with client as c:
        assert (await c.get("/")).json()""": """async def test_entered(client):
    if c := client:
        assert (await c.get("/")).json()""",
            """def test_named(client):
    fetch = client.get
    assert fetch("/")""": """async def test_named(client):
    fetch = client.get
    assert (await fetch("/"))""",
            """def test_item(client):
    for c in [client]:
        assert c.get("/")""": """async def test_item(client):
    for c in [client]:
        assert (await c.get("/"))""",
            "def test_methods_of_a_user": "async def test_methods_of_a_user",
            'assert call(None, "/")': 'assert (await call(None, "/"))',
        },
    )


def test_clients_made_by_hand(tmp_path: Path) -> None:
    """A ``client`` that does no more than that of kwik gives way to it; the others are reported where they are."""
    test = """
        def test_index(client): assert client.get("/").json() == "index"
        def test_twice(client): assert client.get("/").json() == client.get("/").json()
    """
    plain = """
        import pytest
        from fastapi.testclient import TestClient
        @pytest.fixture{0}
        def client({1}):
            {2}
    """
    makes = "with TestClient(kwik_app.app) as c:\n                yield c"
    out = check(
        tmp_path,
        {
            "tests/a/conftest.py": plain.format("", "kwik_app", makes),
            "tests/a/test_a.py": test,
            "tests/b/conftest.py": plain.format("(scope='session')", "kwik_app", "return TestClient(app=kwik_app.app)"),
            "tests/b/test_b.py": test,
            "tests/c/test_c.py": f"""
                import pytest
                from fastapi.testclient import TestClient
                @pytest.fixture(name="client")
                def made(kwik_app, session):
                    "Return a client."
                    yield TestClient(kwik_app.app)
                {test}
            """.replace("\n        def", "\n                def"),
            "tests/d/test_d.py": """
                import pytest
                from fastapi.testclient import TestClient
                @pytest.fixture
                def plain(kwik_app) -> TestClient: return TestClient(kwik_app.app)
                def test_second(client, plain):
                    client.headers["X-Name"] = "own"
                    assert client.get("/").json() == "own"
                    assert plain.get("/").json() == "index"
            """,
            "tests/e/conftest.py": """
                import pytest
                from fastapi.testclient import TestClient
                @pytest.fixture
                def client(kwik_app):
                    c = TestClient(kwik_app.app)
                    c.headers["X-Name"] = "own"
                    yield c
            """,
            "tests/e/test_e.py": 'def test_own(client): assert client.get("/").json() == "own"\n',
            "tests/f/test_f.py": """
                from fastapi import FastAPI
                from fastapi.testclient import TestClient
                app = FastAPI()
                @app.get("/")
                def index(): return "other"
                other = TestClient(app)
                def test_module(): assert other.get("/").json() == "other"
                def test_function(): assert TestClient(app).get("/").json() == "other"
            """,
        },
        {},
        {
            """@pytest.fixture(scope='session')
def client(kwik_app):
    return TestClient(app=kwik_app.app)""": "",
            "def plain(kwik_app) -> TestClient: return TestClient(kwik_app.app)": (
                'def plain(client): return client.sibling(client_address=("testclient", 50001))'
            ),
            """@pytest.fixture
def client(kwik_app):
    c = TestClient(kwik_app.app)
    c.headers["X-Name"] = "own"
    yield c""": """@pytest.fixture
def client(client):
    client.headers["X-Name"] = "own"
    return client""",
            'def test_own(client): assert client.get("/")': (
                'async def test_own(client): assert (await client.get("/"))'
            ),
            'def test_function(): assert TestClient(app).get("/")': (
                "async def test_function():\n    from kwik.testing import KwikClient\n"
                '    assert (await KwikClient(app).get("/"))'
            ),
        },
        *["CV061"] * 5,
    )
    assert out["tests/a/conftest.py"].strip() == ""
    assert "TestClient" not in out["tests/c/test_c.py"]


def test_clients_that_a_fixture_makes(tmp_path: Path) -> None:
    """The requests are awaited of each sibling that such a function gives, and in a function around the client."""
    out = check(
        tmp_path,
        {
            "tests/test_a.py": """
                import pytest
                from fastapi.testclient import TestClient
                @pytest.fixture
                def make_client(kwik_app):
                    def _make(name):
                        made = TestClient(kwik_app.app)
                        made.headers["X-Name"] = name
                        return made
                    return _make
                @pytest.fixture
                def ann(make_client): return make_client("ann")
                @pytest.fixture
                def get(client):
                    def _get(url): return client.get(url)
                    return _get
                def test_made(make_client): assert make_client("ann").get("/").json() == "ann"
                def test_two(make_client):
                    one, two = make_client("one"), make_client("two")
                    assert one.get("/").json() + two.get("/").json() == "onetwo"
                def test_given(ann): assert ann.get("/").json() == "ann"
                def test_closure(get): assert get("/").json() == "index"
            """
        },
        {},
        {
            "def make_client(kwik_app)": "def make_client(client)",
            "TestClient(kwik_app.app)": 'client.sibling(client_address=("testclient", 50001))',
        },
        "CV061",
    )["tests/test_a.py"]
    assert "    async def _get(url): return await client.get(url)\n" in out
    assert 'async def test_closure(get): assert (await get("/")).json() == "index"\n' in out


def test_mocks(tmp_path: Path) -> None:
    """A mock in the place of a coroutine has to give one; what replaces a plain function stays."""
    check(
        tmp_path,
        {
            "tests/test_a.py": """
                from unittest import mock
                from unittest.mock import MagicMock, Mock, call, create_autospec, patch
                import pytest
                from app import services
                from app.crud import crud_books
                from app.services import mailer
                MODULE = "app.services"

                def test_default(admin_context):
                    with patch("app.services.add_book") as add:
                        services.add_book(admin_context)
                    add.assert_called_once_with(admin_context)
                def test_return_value(admin_context):
                    with patch.object(crud_books, "create", return_value=3) as create:
                        assert services.add_book(admin_context) == 3
                    assert create.call_args == call(obj_in=mock.ANY, context=admin_context)
                def test_side_effect(admin_context):
                    with patch.object(crud_books, "create", side_effect=lambda **_: 4):
                        assert services.add_book(admin_context) == 4
                def test_side_effects(admin_context):
                    with patch(f"{MODULE}.add_book", side_effect=[1, ValueError]):
                        assert services.add_book(admin_context) == 1
                        with pytest.raises(ValueError): services.add_book(admin_context)
                def test_wraps(admin_context):
                    with patch.object(crud_books, "create", wraps=crud_books.create) as create:
                        assert services.add_book(admin_context).id == 2
                    assert create.call_count == 1
                def test_autospec(admin_context):
                    with patch.object(mailer, "send", autospec=True) as send:
                        services.notify(admin_context)
                    send.assert_called_once()
                def test_spec(admin_context):
                    with patch.object(mailer, "send", spec=True, return_value=2):
                        assert services.notify(admin_context) == 2
                @patch.object(crud_books, "create")
                @patch("app.services.one", return_value=5)
                def test_decorated(one, create, admin_context):
                    create.return_value = 6
                    assert (services.two(), services.add_book(admin_context)) == (6, 6)
                @patch("app.services.add_book", return_value=7)
                class TestDecorated:
                    def test_in_class(self, add_book): assert services.add_book(None) == 7
                def test_started():
                    patched = patch("app.services.add_book")
                    patched.start().return_value = 8
                    assert services.add_book(None) == 8
                    patched.stop()
                def test_own_mock(monkeypatch):
                    monkeypatch.setattr(services, "add_book", MagicMock(return_value=10))
                    assert services.add_book(None) == 10
                def test_own_mocks():
                    with (
                        patch("app.services.add_book", mock.Mock(return_value=11)),
                        patch.object(mailer, "send", new_callable=Mock, return_value=12),
                    ):
                        assert services.add_book(None) == 11 and services.notify(None) == 12
                def test_result_of_its_own(admin_context):
                    with patch.object(mailer, "send", return_value=MagicMock()) as send:
                        send.return_value.label.return_value = 13
                        assert services.notify(admin_context).label() == 13
                def test_plain_result():
                    with patch("app.services.add_book") as add:
                        add.return_value.label = 21
                        assert services.add_book(None).label == 21
                def test_plain_methods_of_a_result():
                    with patch("app.services.add_book") as add:
                        add.return_value.__iter__.return_value = iter([23])
                        add.return_value.callback_url = "/"
                        found = services.add_book(None)
                        assert ([*found], found.callback_url) == ([23], "/")
                def test_result_of_a_plain_function():
                    with patch("app.services.one") as one:
                        one.return_value.__add__.return_value = 22
                        assert services.two() == 22
                def test_mock_of_a_plain_function(monkeypatch):
                    one = Mock(return_value=14)
                    monkeypatch.setattr(services, "one", one)
                    assert services.two() == 15
                def test_lambda_of_a_plain_function(monkeypatch):
                    monkeypatch.setattr(services, "one", lambda: 1)
                    assert services.two() == 2
                def test_autospec_of_a_function():
                    with patch.object(crud_books, "create", create_autospec(crud_books.create, return_value=16)):
                        assert services.add_book(None) == 16
                def test_object_with_a_spec(admin_context):
                    with patch("app.services.mailer", spec=True) as mailer, patch.object(mailer, "name"):
                        mailer.send.return_value = 17
                        assert services.notify(admin_context) == 17
                def test_a_library():
                    with patch("json.dumps", return_value="x"), patch.dict("os.environ", {"A": "1"}):
                        import json, os
                        assert json.dumps(1) == "x" and os.environ["A"] == "1"
                def test_under_a_decorator():
                    with patch("app.services.load", return_value=19) as load:
                        assert services.use(None) == 19
                    load.assert_called_once_with(None)
                @patch.object(services, "load")
                def test_under_a_decorator_too(load):
                    load.side_effect = [20]
                    assert services.use(None) == 20
                def test_assigned(admin_context):
                    own = services.Mailer()
                    own.send = MagicMock(return_value=18)
                    assert own.send(admin_context) == 18
            """
        },
        {},
        {},
    )


def test_mocks_that_need_an_edit(tmp_path: Path) -> None:
    """What a test puts in the place of a coroutine itself, and mocks of whole objects."""
    check(
        tmp_path,
        {
            "tests/test_a.py": """
                from unittest.mock import AsyncMock, MagicMock, patch
                import pytest
                from app import services
                from app.crud import crud_books

                class Fake:
                    def send(self, context): return 6
                def fake(context): return 2
                def fake_result(value): return MagicMock(return_value=value)
                class TestIn:
                    def fake(self, value): return MagicMock(return_value=value)
                    def test_method_that_makes_a_mock(self, monkeypatch):
                        monkeypatch.setattr(services, "add_book", self.fake(16))
                        assert services.add_book(None) == 16
                def test_function_that_makes_a_mock():
                    with patch("app.services.add_book", fake_result(17)):
                        assert services.add_book(None) == 17
                def test_result_in_a_variable():
                    with patch.object(services, "add_book") as add:
                        book = add.return_value
                        book.label.return_value = 18
                        assert services.add_book(None).label() == 18
                def test_result_of_a_mock_that_is_given():
                    with patch("app.services.add_book", MagicMock()) as add:
                        add.return_value.label.return_value = 19
                        assert services.add_book(None).label() == 19
                def test_lambda(monkeypatch):
                    monkeypatch.setattr(services, "add_book", lambda _: 1)
                    assert services.add_book(None) == 1
                def test_function():
                    with patch("app.services.add_book", fake):
                        assert services.add_book(None) == 2
                def test_mock_in_a_variable(monkeypatch):
                    add = MagicMock(return_value=8)
                    monkeypatch.setattr("app.services.add_book", add)
                    assert services.add_book(1) == 8
                    add.assert_called_once_with(1)
                def test_result():
                    with patch("app.services.add_book") as add:
                        add.return_value.label.return_value = 9
                        assert services.add_book(None).label() == 9
                @patch("app.services.one")
                @patch.object(crud_books, "create", new_callable=MagicMock)
                def test_result_of_a_decorator(create, one):
                    create.return_value.label.side_effect = [10]
                    assert services.add_book(None).label() == 10
                def test_result_by_name(monkeypatch):
                    monkeypatch.setattr(services, "add_book", MagicMock())
                    services.add_book.return_value.label.return_value = 11
                    assert services.add_book(None).label() == 11
                @pytest.fixture
                def created():
                    with patch.object(crud_books, "create") as create: yield create
                def test_result_of_a_fixture(created):
                    created.return_value.label.return_value = 12
                    assert services.add_book(None).label() == 12
                def test_result_in_the_call():
                    with patch("app.services.add_book", **{"return_value.label.return_value": 13}):
                        assert services.add_book(None).label() == 13
                def test_method_of_a_session(session, monkeypatch):
                    monkeypatch.setattr(session, "scalar", lambda _: 14)
                    assert services.count(session) == 14
                def test_result_of_a_session(session):
                    with patch.object(session, "scalar"):
                        session.scalar.return_value.label.return_value = 15
                        assert services.count(session).label() == 15
                def test_shared_mock(monkeypatch):
                    both = MagicMock(return_value=3)
                    monkeypatch.setattr(services, "add_book", both)
                    monkeypatch.setattr(services, "one", both)
                    assert services.add_book(None) == 3 and services.two() == 4
                def test_object():
                    with patch("app.services.mailer") as mailer:
                        mailer.send.return_value = 4
                        assert services.notify(None) == 4
                def test_object_of_its_own(monkeypatch):
                    monkeypatch.setattr(services, "mailer", MagicMock(**{"send.return_value": 5}))
                    assert services.notify(None) == 5
                def test_fake(monkeypatch):
                    monkeypatch.setattr(services, "mailer", Fake())
                    assert services.notify(None) == 6
                def test_factory(monkeypatch):
                    monkeypatch.setattr("app.services.create_session", lambda _: 7)
                    assert services.open_session() == 7
            """
        },
        {
            "test_lambda": "CV051",
            "test_function": "CV051",
            "test_method_that_makes_a_mock": "CV051",
            "test_function_that_makes_a_mock": "CV051",
            "test_mock_in_a_variable": "CV051",
            "test_method_of_a_session": "CV051",
            "test_shared_mock": "CV051",
            "test_result": "CV050",
            "test_result_in_a_variable": "CV050",
            "test_result_of_a_mock_that_is_given": "CV050",
            "test_result_of_a_decorator": "CV050",
            "test_result_by_name": "CV050",
            "test_result_of_a_fixture": "CV050",
            "test_result_in_the_call": "CV050",
            "test_result_of_a_session": "CV050",
            "test_object": "CV050",
            "test_object_of_its_own": "CV050",
            "test_fake": "CV050",
        },
        {
            "lambda _: 1)": "AsyncMock(side_effect=lambda _: 1))",
            "lambda _: 14)": "AsyncMock(return_value=14))",
            "add = MagicMock(": "add = AsyncMock(",
            "return MagicMock(return_value=value)": "return AsyncMock(return_value=value)",
            'patch.object(services, "add_book")': 'patch.object(services, "add_book", return_value=MagicMock())',
            'patch("app.services.add_book", AsyncMock())': (
                'patch("app.services.add_book", AsyncMock(return_value=MagicMock()))'
            ),
            'patch("app.services.add_book") as add': (
                'patch("app.services.add_book", return_value=MagicMock()) as add'
            ),
            "new_callable=AsyncMock)": "new_callable=AsyncMock, return_value=MagicMock())",
            "AsyncMock())\n": "AsyncMock(return_value=MagicMock()))\n",
            'patch.object(crud_books, "create") as create': (
                'patch.object(crud_books, "create", return_value=MagicMock()) as create'
            ),
            '**{"return': 'return_value=MagicMock(), **{"return',
            'patch.object(session, "scalar")': 'patch.object(session, "scalar", return_value=MagicMock())',
            'patch("app.services.add_book", fake)': 'patch("app.services.add_book", AsyncMock(side_effect=fake))',
            '"add_book", both': '"add_book", AsyncMock(return_value=3)',
            'patch("app.services.mailer")': 'patch("app.services.mailer", spec=True)',
            "MagicMock(**": "MagicMock(spec=services.mailer, **",
            "    def send": "    async def send",
        },
    )


def test_objects_that_are_given(tmp_path: Path) -> None:
    """A mock or a fake that a test gives to the code it tests needs coroutines where that awaits them."""
    check(
        tmp_path,
        {
            "src/app/shelves.py": """
                from kwik.crud import Context
                from sqlalchemy.orm import Session
                from app.crud import crud_books
                from app.models import Book
                from app.services import Mailer
                class Repo:
                    def count(self, session: Session): return session.scalar(1)
                class Service:
                    def __init__(self, session: Session): self.session = session
                    def name(self): return "service"
                    def save(self, one):
                        self.session.add(one)
                        self.session.flush()
                        return one
                def report(repo: Repo, session: Session): return repo.count(session)
                def total(ctx: Context): return ctx.session.scalar(1)
                def add(ctx): return crud_books.create(obj_in=Book(), context=ctx)
                def announce(): return Mailer().send(None)
                class Stock:
                    @staticmethod
                    def count(session: Session): return session.scalar(1)
                def in_stock(): return Stock.count(None)
            """,
            "tests/test_a.py": """
                from unittest.mock import AsyncMock, MagicMock, Mock, create_autospec, patch
                import pytest
                from kwik.crud import Context
                from sqlalchemy.orm import Session
                from app.api import get_mailer
                from app.crud import crud_books
                from app.services import Mailer, Sender, count
                from app.shelves import Repo, Service, Stock, add, announce, in_stock, report, total
                class FakeMailer:
                    def send(self, context): return 4
                class OtherMailer:
                    def send(self, context): return 7
                class FakeRepo:
                    def count(self, session): return 3
                class FakeSession:
                    def __init__(self): self.added = []
                    def add(self, one): self.added.append(one)
                    def flush(self): ...
                @pytest.fixture
                def repo():
                    mock = MagicMock()
                    mock.count.return_value = 3
                    return mock

                def test_mock(repo): assert report(repo, None) == 3
                def test_session(): assert Service(Mock()).save(1) == 1
                def test_spec():
                    session = MagicMock(spec=Session)
                    Service(session).save(1)
                    session.flush.assert_called_once()
                def test_autospec(): Service(create_autospec(Session, instance=True)).save(1)
                def test_fake():
                    session = FakeSession()
                    Service(session).save(1)
                    assert session.added == [1]
                def test_fake_repo(): assert report(FakeRepo(), None) == 3
                def test_fake_repo_again(): assert report(FakeRepo(), None) == 3
                def test_context():
                    ctx = Context(session=MagicMock(**{"scalar.return_value": 3}), user=None)
                    assert total(ctx) == 3
                def test_mock_of_a_context(): assert add(MagicMock()).id == 0

                def test_again(repo): assert repo.count.return_value == 3
                def test_dependency(client, kwik_app, monkeypatch):
                    monkeypatch.setitem(kwik_app.app.dependency_overrides, get_mailer, FakeMailer)
                    assert client.get("/send").json() == 4
                def test_function_for_a_dependency(client, kwik_app, monkeypatch):
                    def make(): return MagicMock(**{"send.return_value": 5})
                    monkeypatch.setitem(kwik_app.app.dependency_overrides, get_mailer, make)
                    assert client.get("/send").json() == 5
                def test_lambda_for_a_dependency(client, kwik_app, monkeypatch):
                    by = MagicMock()
                    by.send.return_value = 14
                    monkeypatch.setitem(kwik_app.app.dependency_overrides, get_mailer, lambda: by)
                    assert client.get("/send").json() == 14
                def test_mock_of_a_session():
                    session = MagicMock()
                    session.scalar.return_value.label.return_value = 6
                    assert count(session).label() == 6
                def test_result_of_a_method():
                    shelf = Mock()
                    shelf.count.return_value.label.return_value = 8
                    assert report(shelf, None).label() == 8
                def test_result_of_an_object():
                    with patch("app.shelves.Mailer") as made:
                        made.return_value.send.return_value.label.return_value = 9
                        assert announce().label() == 9
                def test_object_of_a_class():
                    with patch("app.shelves.Mailer", return_value=OtherMailer()): assert announce() == 7
                def test_mock_of_a_class():
                    fake = Mock(**{"send.return_value": 10})
                    with patch("app.shelves.Mailer", return_value=fake): assert announce() == 10
                def test_mock_that_gives_a_mock(monkeypatch):
                    given = MagicMock(**{"send.return_value": 12})
                    monkeypatch.setattr("app.shelves.Mailer", MagicMock(return_value=given))
                    assert announce() == 12
                def test_class_in_a_variable(monkeypatch):
                    made = MagicMock()
                    made.return_value.send.return_value = 15
                    monkeypatch.setattr("app.shelves.Mailer", made)
                    assert announce() == 15
                def test_class_with_a_spec(monkeypatch):
                    of_class = MagicMock(spec=Mailer)
                    of_class.return_value.send.return_value = 16
                    monkeypatch.setattr("app.shelves.Mailer", of_class)
                    assert announce() == 16
                def test_class_that_gives_a_spec(monkeypatch):
                    made = MagicMock(return_value=MagicMock(spec=Mailer, **{"send.return_value": 17}))
                    monkeypatch.setattr("app.shelves.Mailer", made)
                    assert announce() == 17
                def test_static_method(monkeypatch):
                    stock = MagicMock()
                    stock.count.return_value = 18
                    monkeypatch.setattr("app.shelves.Stock", stock)
                    assert in_stock() == 18
                def test_right_static_method(monkeypatch):
                    monkeypatch.setattr("app.shelves.Stock", MagicMock(spec=Stock, **{"count.return_value": 19}))
                    assert in_stock() == 19
                def test_class_that_raises(monkeypatch):
                    monkeypatch.setattr("app.shelves.Mailer", MagicMock(side_effect=ValueError))
                    with pytest.raises(ValueError): announce()
                def test_mock_in_a_tuple():
                    other, one = 1, Mock()
                    one.count.return_value = 20
                    assert report(one, None) == 20
                def test_result_of_a_class():
                    with patch("app.shelves.Mailer") as made:
                        made.return_value = given = Mock()
                        given.send.return_value = 13
                        assert announce() == 13
                def test_assigned():
                    sender = Sender(Mailer())
                    sender.by = Mock()
                    sender.by.send.return_value = 11
                    assert sender.run() == 11

                def test_unused(): assert Service(Mock()).name() == "service"
                def test_right_spec(): assert report(MagicMock(spec=Repo, **{"count.return_value": 3}), Mock()) == 3
                def test_patched():
                    with patch.object(crud_books, "create", return_value=2): assert add(MagicMock()) == 2
                def test_real(session): assert report(Repo(), session) == 1
            """,
        },
        dict.fromkeys(
            [
                *("test_mock", "test_session", "test_spec", "test_autospec", "test_fake", "test_fake_repo"),
                *("test_context", "test_mock_of_a_context", "test_dependency", "test_function_for_a_dependency"),
                "test_lambda_for_a_dependency",
                *("test_mock_of_a_session", "test_result_of_a_method", "test_result_of_an_object"),
                *("test_object_of_a_class", "test_mock_of_a_class", "test_assigned"),
                *("test_mock_that_gives_a_mock", "test_result_of_a_class"),
                *("test_class_in_a_variable", "test_class_with_a_spec", "test_static_method", "test_mock_in_a_tuple"),
            ],
            "CV050",
        )
        | {"test_fake_repo_again": ""},
        {
            "from sqlalchemy.orm import Session": "from sqlalchemy.ext.asyncio import AsyncSession",
            "mock = MagicMock()": "mock = MagicMock(spec=Repo)",
            "Service(Mock()).save": "Service(Mock(flush=AsyncMock())).save",
            "    session = MagicMock(spec=Session)\n": "    session = MagicMock()\n    session.flush = AsyncMock()\n",
            "create_autospec(Session, ": "create_autospec(AsyncSession, ",
            "    def flush": "    async def flush",
            "    def count": "    async def count",
            "session=MagicMock(**": "session=MagicMock(spec=AsyncSession, **",
            "def test_mock_of_a_context(": "def test_mock_of_a_context(admin_context",
            "assert (await add(MagicMock())).id == 0": "assert (await add(admin_context)).id == 2",
            "    def send": "    async def send",
            "by = MagicMock()": "by = MagicMock(spec=Mailer)",
            'MagicMock(**{"send': 'MagicMock(spec=Mailer, **{"send',
            "    session = MagicMock()\n    session.scalar": (
                "    session = MagicMock(spec=AsyncSession)\n"
                "    session.scalar.return_value = MagicMock()\n    session.scalar"
            ),
            "shelf = Mock()": "shelf = Mock(spec=Repo)\n    shelf.count.return_value = MagicMock()",
            'patch("app.shelves.Mailer") as made:': (
                'patch("app.shelves.Mailer", spec=True) as made:\n'
                "        made.return_value.send.return_value = MagicMock()"
            ),
            'fake = Mock(**{"send': 'fake = Mock(spec=Mailer, **{"send',
            "made.return_value = given = Mock()": "made.return_value = given = Mock(spec=Mailer)",
            "sender.by = Mock()": "sender.by = Mock(spec=Mailer)",
            "    made.return_value.send.return_value = 15": (
                "    made.return_value = MagicMock(spec=Mailer)\n    made.return_value.send.return_value = 15"
            ),
            "stock = MagicMock()": "stock = MagicMock(spec=Stock)",
            "other, one = 1, Mock()": "other, one = 1, Mock(spec=Repo)",
            "of_class = MagicMock(spec=Mailer)": "of_class = MagicMock(return_value=MagicMock(spec=Mailer))",
        },
        "CV050",  # nothing shows that `test_unused` calls no method that awaits
    )


def test_fixtures_by_name(tmp_path: Path) -> None:
    """``getfixturevalue`` sets up an async fixture where no event loop runs, and gives what is set up already."""
    check(
        tmp_path,
        {
            "tests/test_a.py": """
                import pytest
                from app.crud import crud_books
                from app.models import Book

                @pytest.fixture
                def book(admin_context): return crud_books.create(obj_in=Book(), context=admin_context)
                @pytest.fixture
                def make_book(admin_context):
                    def _make(): return crud_books.create(obj_in=Book(), context=admin_context)
                    return _make
                @pytest.fixture
                def plain(): return 1
                @pytest.fixture
                def by_name(request): return request.getfixturevalue("book")

                def by_helper(request, name="plain"): return request.getfixturevalue("book")
                def plain_by_helper(request): return request.getfixturevalue("plain")
                def ready_by_helper(request): return request.getfixturevalue("book")

                def test_in_sync_test(request): assert request.getfixturevalue("book").id == 2
                def test_plain(request, session):
                    session.flush()
                    assert request.getfixturevalue("plain") == 1
                def test_ready(request, book, session):
                    session.flush()
                    assert request.getfixturevalue("book") is book
                @pytest.mark.usefixtures("book")
                def test_marked(request, session):
                    session.flush()
                    assert request.getfixturevalue("book").id == 2
                def test_through_what_is_ready(request, session):
                    session.flush()
                    assert request.getfixturevalue("make_book")().id == 2
                def test_in_sync_fixture(by_name, session):
                    session.flush()
                    assert by_name.id == 2
                def test_plain_by_helper(request, session):
                    session.flush()
                    assert plain_by_helper(request) == 1
                def test_ready_by_helper(request, book, session):
                    session.flush()
                    assert ready_by_helper(request) is book
                @pytest.mark.parametrize("name", ["admin_context"])
                def test_ready_by_a_name(request, session, name):
                    session.flush()
                    assert request.getfixturevalue(name).session is session
                def test_late_by_helper(request, session):
                    session.flush()
                    assert by_helper(request).id == 2
                def test_late(request, session):
                    session.flush()
                    assert request.getfixturevalue("book").id == 2
                def test_late_function(request): assert request.getfixturevalue("make_book")().id == 2
                def test_late_client(request, session):
                    session.flush()
                    assert request.getfixturevalue("client").get("/").json() == "index"
            """
        },
        dict.fromkeys(["test_late", "test_late_function", "test_late_client", "test_late_by_helper"], "CV052"),
        {
            "def test_late(request, session)": "def test_late(request, session, book)",
            "def test_late_by_helper(request, session)": "def test_late_by_helper(request, session, book)",
            "def test_late_function(request)": "def test_late_function(request, make_book)",
            "def test_late_client(request, session)": "def test_late_client(request, session, client)",
        },
    )


def test_fixtures_by_a_name_that_is_not_literal(tmp_path: Path) -> None:
    """A mark of the test says which it may be."""
    check(
        tmp_path,
        {
            "tests/test_a.py": """
                import pytest
                from app.crud import crud_books
                from app.models import Book
                @pytest.fixture
                def book(admin_context): return crud_books.create(obj_in=Book(), context=admin_context)
                @pytest.fixture
                def other(book): return book
                @pytest.mark.parametrize("name", ["book", "other"])
                def test_marked(request, session, name):
                    session.flush()
                    assert request.getfixturevalue(name).id > 1
            """
        },
        {"test_marked": "CV052"},
        {"def test_marked(request, session, name)": "def test_marked(request, session, name, book, other)"},
    )


def test_objects_that_the_session_holds(tmp_path: Path) -> None:
    """A request unloads what is not a plain column."""
    check(
        tmp_path,
        {
            "tests/test_a.py": """
                import pytest
                from kwik.testing import IdentityAwareTestClient
                from app.crud import crud_books
                from app.models import Book

                @pytest.fixture
                def book(admin_context): return crud_books.create(obj_in=Book(), context=admin_context)
                @pytest.fixture
                def loose(): return Book()
                @pytest.fixture
                def make_book(admin_context):
                    def _make():
                        one = Book()
                        return crud_books.create(obj_in=one, context=admin_context)
                    return _make

                def send(c): return c.get("/")

                def test_column(client, book):
                    client.get("/")
                    assert book.id == 2
                def test_before(client, book):
                    assert book.pages == []
                    client.get("/")
                def test_loose(client, loose, session):
                    session.flush()
                    client.get("/")
                    assert loose.pages == []
                def test_bound_after(client, admin_context):
                    client.get("/")
                    book = crud_books.create(obj_in=Book(), context=admin_context)
                    assert book.pages == []
                def test_bound_again(client, book, admin_context):
                    client.get("/")
                    book = crud_books.create(obj_in=Book(), context=admin_context)
                    assert book.pages == []
                def test_response(client, book):
                    pages = client.get("/").json()
                    assert pages.title() == "Index"
                def test_in_the_request(client, book): assert client.get("/" + "".join(book.pages)).json()
                def test_fixture(client, book):
                    client.get("/")
                    assert book.pages == [] and book.pages == []
                def test_deferred(client, admin_context):
                    book = crud_books.create(obj_in=Book(), context=admin_context)
                    assert client.get("/").json() == "index" + "".join(book.blurb)
                def test_added(client, session):
                    book = Book()
                    session.add(book)
                    session.flush()
                    client.get("/")
                    assert book.pages == []
                def test_as_a_user(client, book):
                    IdentityAwareTestClient(client).get_as(None, "/")
                    assert book.pages == []
                def test_through_a_helper(client, book):
                    send(client)
                    assert book.pages == []
                def test_loaded(client, book, session):
                    client.get("/")
                    session.refresh(book, ["pages", "blurb"])
                    assert book.pages == [] and book.blurb == []
                def test_written(client, book):
                    client.get("/")
                    book.title = "new"
                    book.blurb = "new"
                def test_made(client, make_book):
                    book = make_book()
                    client.get("/")
                    assert book.pages == []
                def test_unpacked(client, make_book, session):
                    one, other = make_book(), make_book()
                    client.get("/")
                    assert one.id == 2 and other.pages == []
                class TestIn:
                    @pytest.fixture(autouse=True)
                    def setup(self, client, book, session):
                        self.client, self.book, self.session = client, book, session
                    def test_kept(self):
                        self.client.get("/")
                        assert self.book.pages == []
                class TestAfterSetup:
                    @pytest.fixture(autouse=True)
                    def setup(self, client, book, session):
                        self.book, self.session = book, session
                        self.response = client.get("/")
                    def test_response_of_setup(self): assert self.response.json() == "index"
                    def test_after_setup(self):
                        assert self.book.pages == []
                @pytest.fixture
                def pair(book): return book, 1
                def test_pair(client, pair, session):
                    first, _ = pair
                    client.get("/")
                    assert first.pages == []
            """
        },
        dict.fromkeys(
            [
                *("test_fixture", "test_deferred", "test_added", "test_made", "test_as_a_user"),
                *("test_through_a_helper", "test_unpacked", "test_kept", "test_after_setup", "test_pair"),
            ],
            "CV053",
        ),
        {
            "test_fixture(client, book)": "test_fixture(client, book, session)",
            "    assert book.pages == [] and": (
                '    await session.refresh(book, ["pages"])\n    assert book.pages == [] and'
            ),
            '    assert (await client.get("/")).json() == "index" + "".join(book.blurb)': (
                '    response = await client.get("/")\n    await admin_context.session.refresh(book, ["blurb"])\n'
                '    assert response.json() == "index" + "".join(book.blurb)'
            ),
            """    await session.flush()
    await client.get("/")
    assert book.pages""": """    await session.flush()
    await client.get("/")
    await session.refresh(book, ["pages"])
    assert book.pages""",
            """    book = await make_book()
    await client.get("/")
""": """    book = await make_book()
    await client.get("/")
    await session.refresh(book, ["pages"])
""",
            "test_made(client, make_book)": "test_made(client, make_book, session)",
            "test_through_a_helper(client, book)": "test_through_a_helper(client, book, session)",
            "    await send(client)\n": '    await send(client)\n    await session.refresh(book, ["pages"])\n',
            "    assert first.pages": '    await session.refresh(first, ["pages"])\n    assert first.pages',
            "    assert one.id == 2 and": '    await session.refresh(other, ["pages"])\n    assert one.id == 2 and',
            "        assert self.book": (
                '        await self.session.refresh(self.book, ["pages"])\n        assert self.book'
            ),
            "test_as_a_user(client, book)": "test_as_a_user(client, book, session)",
            """get_as(None, "/")
""": """get_as(None, "/")
    await session.refresh(book, ["pages"])
""",
        },
        *["CV045"] * 2,  # what `create` gives has no relationship loaded, in the two tests that read one of that
    )


@pytest.mark.parametrize("gives", ["return client", "yield client"])
def test_a_fixture_that_passes_the_client_on(tmp_path: Path, gives: str) -> None:
    """Its value is still kwik's client."""
    check(
        tmp_path,
        {
            "tests/test_a.py": f"""
                import pytest
                from fastapi.testclient import TestClient
                @pytest.fixture
                def named(client: TestClient) -> TestClient:
                    client.headers["X-Name"] = "named"
                    {gives}
                def test_named(named: TestClient): assert named.get("/").json() == "named"
            """
        },
        {},
        {},
    )


def test_a_fixture_that_gives_the_client_in_a_tuple(tmp_path: Path) -> None:
    """What takes an item of the tuple gets kwik's client, or the one that sends its requests as a user."""
    check(
        tmp_path,
        {
            "tests/test_a.py": """
                import pytest
                from kwik.testing import IdentityAwareTestClient
                @pytest.fixture
                def both(client): return client, 1
                @pytest.fixture
                def api(client): return IdentityAwareTestClient(client)
                @pytest.fixture
                def as_admin(api): return api, "admin"
                def test_unpacked(both):
                    c, _ = both
                    assert c.get("/").json() == "index"
                def test_item(both): assert both[0].get("/").json() == "index"
                def test_given(both):
                    def fetch(c, number): return c.get("/").json() * number
                    assert fetch(*both) == "index"
                class TestIn:
                    @pytest.fixture(autouse=True)
                    def setup(self, client, session): self.client, self.session = client, session
                    def test_attribute(self): assert self.client.get("/").json() == "index"
                def test_a_user(as_admin):
                    api, admin = as_admin
                    assert api.get_as(admin, "/").json() == "index"
                def read(ident): return ident.get_as(None, "/").json()
                def test_a_user_of_a_helper(as_admin): assert read(as_admin[0]) == "index"
                class TestAsAUser:
                    @pytest.fixture(autouse=True)
                    def setup(self, api, session): self.api, self.admin = api, "admin"
                    def test_attribute_of_a_user(self): assert self.api.get_as(self.admin, "/").json() == "index"
            """
        },
        {"test_given": "CV011"},
        {
            "def test_given(both)": "async def test_given(both)",
            "    def fetch(c, number): return c.get": "    async def fetch(c, number): return (await c.get",
            '("/").json() * number\n    assert fetch(*both)': '("/")).json() * number\n    assert (await fetch(*both))',
        },
    )


def test_a_client_that_a_subclass_sets(tmp_path: Path) -> None:
    """A base class or a mixin of the tests has helpers for it, and may say that it is there."""
    out = check(
        tmp_path,
        {
            "tests/base.py": """
                from fastapi.testclient import TestClient
                class Base:
                    client: TestClient
                    def fetch(self, path="/"): return self.client.get(path).json()
                class Mixin:
                    client = None
                    def send(self): return self.client.post("/").json()
                class Users:
                    def read(self): return self.identity.get_as(None, "/").json()
            """,
            "tests/test_a.py": """
                import pytest
                from kwik.testing import IdentityAwareTestClient
                from tests.base import Base, Mixin, Users
                class TestOne(Base):
                    @pytest.fixture(autouse=True)
                    def setup(self, client): self.client = client
                    def test_one(self): assert self.fetch() == "index"
                class WithClient(Mixin, Users):
                    @pytest.fixture(autouse=True)
                    def setup(self, client): self.client, self.identity = client, IdentityAwareTestClient(client)
                class TestTwo(WithClient):
                    def test_two(self): assert self.send() == "changed" and self.read() == "index"
            """,
        },
        {},
        {},
    )["tests/base.py"]
    assert "    client: TestClient\n" in out


SYNC_CODE = {
    "pyproject.toml": '[tool.kwik-migrate]\nrunner = "app.runner:runner"\nkeep_sync = ["app.kept"]\n',
    "src/app/kept.py": """
        from sqlalchemy.orm import Session
        def total(session: Session): return session.scalar(1)
    """,
}


def test_a_test_of_sync_code_keeps_its_mocks(tmp_path: Path) -> None:
    """One that has a finding for the session it gives to such code is not changed besides: its mocks have their own."""
    out = check(
        tmp_path,
        SYNC_CODE
        | {
            "tests/test_a.py": """
                from unittest import TestCase
                from unittest.mock import MagicMock
                from fastapi.testclient import TestClient
                from app import services
                from app.kept import total
                def test_kept(session, monkeypatch, client: TestClient):
                    monkeypatch.setattr(services, "add_book", MagicMock(return_value=1))
                    assert total(session) == 1
                def test_other(monkeypatch):
                    monkeypatch.setattr(services, "add_book", MagicMock(return_value=2))
                    assert services.add_book(None) == 2
                def test_given(session):
                    by = MagicMock(**{"send.return_value": 3})
                    assert total(session) == 1
                    assert services.deliver(by, None) == 3
                class TestIn(TestCase):
                    def test_in_a_test_case(self):
                        by = MagicMock(**{"send.return_value": 4})
                        self.assertEqual(services.deliver(by, None), 4)
            """
        },
        {"test_kept": "CV051 CV054", "test_given": "CV050 CV054", "test_in_a_test_case": "CV050 CV054"},
        {
            '"add_book", MagicMock(return_value=1)': '"add_book", AsyncMock(return_value=1)',
            "def test_given(session)": "async def test_given(sync_session)",
            "def test_in_a_test_case": "async def test_in_a_test_case",
            "import TestCase": "import IsolatedAsyncioTestCase",
            "(TestCase)": "(IsolatedAsyncioTestCase)",
            "MagicMock(**": "MagicMock(spec=services.Mailer, **",
            "assert services.deliver(by, None)": "assert (await services.deliver(by, None))",
            "(services.deliver(by, None)": "(await services.deliver(by, None)",
            "def test_kept(session, monkeypatch, client: TestClient)": "def test_kept(sync_session, monkeypatch)",
            "total(session)": "total(sync_session)",
        },
    )["tests/test_a.py"]
    assert 'client: TestClient):\n    monkeypatch.setattr(services, "add_book", MagicMock(return_value=1))\n' in out
    assert 'monkeypatch.setattr(services, "add_book", AsyncMock(return_value=2))\n' in out


def test_a_test_of_sync_code_keeps_its_requests(tmp_path: Path) -> None:
    """It is left as it is, also where it uses the client."""
    test = "def test_kept(session, client):\n    client.get('/')\n    assert total(session) == 1\n"
    files = {name: dedent(text) for name, text in (APP | SYNC_CODE).items()}
    found = convert_files(tmp_path, files | {"tests/test_a.py": f"from app.kept import total\n{test}"})
    assert found.files["tests/test_a.py"].endswith(test)
    assert "CV054" in found.codes
