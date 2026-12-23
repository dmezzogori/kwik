"""
Tests for the reports on session state, removed names and code that stays sync.

A comment ``# CV039`` at the end of a line of a snippet says that this line has an entry with that code: each test
compares all the entries of its project with all the comments, so a line without one is a negative case.
"""

import re
import time
from pathlib import Path
from textwrap import indent

import pytest
from kwik_migrate.convert import findings, report_state
from kwik_migrate.convert.analysis import Analysis
from kwik_migrate.convert.config import Config
from kwik_migrate.convert.manifest import Manifest
from kwik_migrate.convert.pipeline import convert
from kwik_migrate.convert.report_state import OTHER_OBJECT, OWN_SESSION, report
from kwik_migrate.report import Entry

from tests.conftest import write

from .conftest import analyse_, check_invariants, project, symbol_row, write_files
from .snippets import HEADER, KWIK, LOAD

EXPECTED_CODE = re.compile(r"CV\d{3}")
EXPECTED = re.compile(r"#((?: CV\d{3})+)$")
TOOL = '[tool.kwik-migrate]\nkeep_sync = ["app.kept"]\n'
GET = "@router.get('/')\n"


def analysed(tmp_path: Path, source: str, tests: str = "", *, tool: str = TOOL, **files: str) -> Analysis:
    """Analyse the module ``app.m``, the other ``files`` of ``app`` and one of ``tests``, with the usual imports."""
    write(tmp_path / "pyproject.toml", tool)
    sources = {f"src/app/{name}.py": HEADER + text for name, text in {"m": source, **files}.items()}
    if tests:
        sources["tests/test_m.py"] = HEADER + tests
    analysis = analyse_(tmp_path, project(tmp_path, sources))
    check_invariants(analysis)
    return analysis


def entries_of(analysis: Analysis) -> list[Entry]:
    """Return what is reported of a project."""
    return report(analysis, Config.load(analysis.facts.config.root))


def check(tmp_path: Path, source: str, tests: str = "", *, tool: str = TOOL, **files: str) -> list[Entry]:
    """Assert that the entries of a project are those its comments announce, in the order of the source."""
    analysis = analysed(tmp_path, source, tests, tool=tool, **files)
    entries = entries_of(analysis)
    expected = [
        (module.path, number, code)
        for module in sorted(analysis.facts.symbols.index.iter_modules(), key=lambda module: str(module.path))
        for number, line in enumerate(module.wrapper.module.code.splitlines(), start=1)
        if (found := EXPECTED.search(line))
        for code in found[1].split()
    ]
    assert [(entry.path, entry.line, entry.code) for entry in entries] == expected
    return entries


# -- the generators of kwik ------------------------------------------------------------------------------------


@pytest.mark.parametrize(
    "body",
    [
        "session = next(_get_session(given))  # CV022",
        "for session in _get_session(given): session.info  # CV022",
        "[session.info for session in _get_session(given)]  # CV022",
        "list(_commit_session(given))  # CV022",
        "yield from _get_session(given)  # CV022",
        "generator = _get_session(given)  # CV022\nyield from generator",
        "generator = _get_session(given)  # CV022\nsession = next(generator)\nsession.info",
        "generator: object = _get_session(given)  # CV022\nfor session in generator: ...",
        "generator = _commit_session(given)  # CV022\ngenerator.throw(given)",
        "with contextmanager(_get_session)(given) as session: ...  # CV022",
        "with contextmanager(session_module._get_session)(given) as session: ...  # CV022",
        # Once in a function.
        "next(_get_session(given))  # CV022\nnext(_get_session(given))",
        # As 2.0 has it, and what is no call.
        "async for session in _get_session(given): ...",
        "generator = _get_session(given)\nsession = await anext(generator)\nawait generator.aclose()",
        "async with asynccontextmanager(_get_session)(given) as session: ...",
        "return Depends(_get_session), Depends(_commit_session), [_get_session]",
        "return _get_session(given)",
    ],
)
def test_generator_of_kwik_that_is_read_by_hand(tmp_path: Path, body: str) -> None:
    """The dependencies for a session are async generators in 2.0, which ``next`` and ``for`` cannot read."""
    source = (
        "from contextlib import asynccontextmanager, contextmanager\n"
        "from kwik.dependencies import session as session_module\n"
        "from kwik.dependencies.session import _commit_session, _get_session\n"
        f"{'' if 'yield' in body else 'async '}def f(given):\n{indent(body, '    ')}\n"
    )
    for entry in check(tmp_path, source):
        reason = findings.MANAGED if "contextmanager(" in body else findings.ITERATED
        assert entry.message.startswith("`app.m.f` uses `kwik.dependencies.session._")
        assert (entry.message.partition(": ")[2], entry.fix) == (reason, report_state.READ_ASYNC.format("f"))


# -- the session factory of the application --------------------------------------------------------------------


@pytest.mark.parametrize(
    "body",
    [
        "return request.app.state.SessionLocal  # CV036",
        "make = request.app.state.SessionLocal  # CV036",
        # Entered by the conversion, which awaits what the session does.
        "with request.app.state.SessionLocal() as session:\n        return session.scalar(1)",
        "return made(lambda: request.app.state.SessionLocal())  # CV036",
        "return made(\n        request.app.state\n        .SessionLocal,  # CV036\n    )",
        "return request.app.state.SessionLocal or request.app.state.SessionLocal  # CV036 CV036",
        # The form of 2.0, writes, and what is not the factory of the application.
        (
            "async def inner():\n        async with request.app.state.SessionLocal() as session:\n"
            "            made(session)"
        ),
        (
            "async def inner():\n        async with request.app.state.SessionLocal.begin() as session:\n"
            "            made(session)"
        ),
        "with request.app.state.SessionLocal.begin() as session:\n        return session.scalar(1)",
        "with session_scope(session=request.app.state.SessionLocal(), commit=True) as s:\n        return s.scalar(1)",
        (
            "async def inner():\n        async with async_session_scope(request.app.state.SessionLocal()) as session:\n"
            "            made(session)"
        ),
        "return made(session_scope(session=request.app.state.SessionLocal()))  # CV036",
        "s = request.app.state.SessionLocal()  # CV036\n    return s.scalar(1)",
        "request.app.state.SessionLocal = made",
        "return request.app.state.settings",
        "return request.state.SessionLocal",
        "return made.SessionLocal",
    ],
)
def test_read_of_the_session_factory_of_the_application(tmp_path: Path, body: str) -> None:
    """Each read of ``app.state.SessionLocal`` is reported, called or not, and no write."""
    imports = "from fastapi import Request\nfrom kwik.database import async_session_scope\n"
    check(tmp_path, f"{imports}{GET}def route(request: Request):\n    {body}\n")


@pytest.mark.parametrize(
    "body",
    [
        "store(request.app.state.SessionLocal)",
        "store(name='y', make=request.app.state.SessionLocal)",
        "await run_in_threadpool(store, request.app.state.SessionLocal)",
        "Export(request.app.state.SessionLocal).run()",
        "give(request.app.state.SessionLocal())",
        "await stored(request.app.state.SessionLocal)",
        # Nothing says what is done with it, or nothing awaits the function.
        "plain(request.app.state.SessionLocal)  # CV036",
        "made(request.app.state.SessionLocal, store)  # CV036",
        "store(made, request.app.state.SessionLocal)  # CV036",
        "store(request.app.state.SessionLocal or made)  # CV036",
        "made([store(request.app.state.SessionLocal) for _ in 'ab'])",
        "made(lambda: store(request.app.state.SessionLocal))  # CV036",
    ],
)
def test_the_session_factory_that_a_function_gets(tmp_path: Path, body: str) -> None:
    """The conversion follows what a function does with it when its annotation says what it is."""
    source = (
        "from fastapi import Request\nfrom fastapi.concurrency import run_in_threadpool\n"
        "from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker\nfrom sqlalchemy.orm import sessionmaker\n"
        "def store(make: sessionmaker[Session], name=''):\n    with session_scope(session=make()) as session:\n"
        "        session.scalar(1)\n"
        "async def stored(make: async_sessionmaker[AsyncSession]):\n    async with make() as session:\n"
        "        await session.scalar(1)\n"
        "class Export:\n    def __init__(self, make: sessionmaker[Session]):\n        self.make = make\n"
        "    def run(self):\n        with self.make() as session:\n            session.scalar(1)\n"
        "def give(session: Session):\n    session.scalar(1)\ndef plain(make):\n    made(make)\n"
        f"{GET}async def route(request: Request):\n    {body}\n"
        f"{GET}def each(session: Session):\n    store(made)\n    Export(made).run()\n    give(session)\n"
    )
    check(tmp_path, source)


def test_session_factory_of_an_object_that_is_no_application(tmp_path: Path) -> None:
    """An attribute of that name of a class of the project is another one."""
    source = (
        "from sqlalchemy.orm import sessionmaker\nclass State:\n    SessionLocal: sessionmaker\n"
        "class Holder:\n    state: State\ndef read(app: Holder):\n    return app.state.SessionLocal\n"
        "def other(application: FastAPI):\n    return application.state.SessionLocal  # CV036\n"
    )
    check(tmp_path, f"from fastapi import FastAPI\n{source}")


def test_message_on_the_session_factory(tmp_path: Path) -> None:
    """The entry says what the factory makes in 2.0."""
    source = f"{GET}def route(app):\n    return app.state.SessionLocal  # CV036\n"
    [entry] = check(tmp_path, source)
    assert entry.message == (
        "`app.state.SessionLocal` is an `async_sessionmaker` in 2.0: what it makes is an `AsyncSession`"
    )
    assert (entry.severity, entry.family) == ("review", "conversion")
    assert entry.fix == (
        "check what the session it makes is used for: `async with` enters it, and its methods are awaited"
    )


def test_code_in_a_message(tmp_path: Path) -> None:
    """A message shows an expression on one line, without the comments in it."""
    source = (
        "book = session.get(Book, 1)\nsession.expire(  # all of it\n    book,\n)\n"
        "made(\n    book  # which one\n    # and what\n    .title,  # CV037\n)"
    )
    [entry] = check_body(tmp_path, source)
    assert entry.message.startswith("`book.title` is read after `session.expire(book)` on line ")


# -- removed names ---------------------------------------------------------------------------------------------


@pytest.mark.parametrize(
    "source",
    [
        "from kwik.crud.autocrud import _sort_query  # CV080\n",
        "from kwik.crud.autocrud import AutoCRUD, _sort_query as sort  # CV080\nsort()\n",
        "from kwik.crud.autocrud import (\n    AutoCRUD,\n    _sort_query,  # CV080\n)\n",
        "def f():\n    from kwik.crud.autocrud import _sort_query  # CV080\n",
        "from kwik.testing.fixtures import WorkerClient  # CV080\nWorkerClient.request\n",
        "from kwik.testing.fixtures import worker_client\nworker_client.WorkerClient.request  # CV080\n",
        "from kwik.crud import autocrud\nautocrud._sort_query()  # CV080\n",
        "import kwik.crud.autocrud\nkwik.crud.autocrud._sort_query  # CV080\n",
        (
            "import kwik.crud.autocrud as ac\ndef f(x: ac.AutoCRUD, y=ac._sort_query):  # CV080\n"
            "    ac._sort_query  # CV080\n"
        ),
        "from kwik.testing import fixtures\nclass Client(fixtures.WorkerClient): ...  # CV080\n",
        # Names that stay, and names of the project.
        "from kwik.crud.autocrud import AutoCRUD, sort_query\n",
        "from kwik.testing.fixtures import auth_store, client, kwik_allowed_thread_prefixes, kwik_app\n",
        "from kwik.crud import autocrud\nautocrud.sort_query()\n",
        "class WorkerClient: ...\nWorkerClient()\n",
        "from kwik.testing.fixtures import *\ndef f(c: WorkerClient): ...\n",
        "class Tools:\n    _sort_query = 1\nTools._sort_query\n",
    ],
)
def test_removed_name(tmp_path: Path, source: str) -> None:
    """A removed name is reported where it is imported, or where a module gives it."""
    check(tmp_path, source)


def test_function_that_works_on_a_sync_connection(tmp_path: Path) -> None:
    """Nothing is reported of it, as of the scripts of a migration."""
    source = (
        "from kwik.crud import autocrud\ndef upgrade(connection: sqlalchemy.Connection, app):\n"
        "    return app.state.SessionLocal, autocrud._sort_query\n"
    )
    check(tmp_path, source)


def test_removed_name_that_a_module_of_the_project_passes_on(tmp_path: Path) -> None:
    """The import from kwik is reported, and not those of the module that has it."""
    check(
        tmp_path,
        "from app.compat import _sort_query\n_sort_query()\n",
        compat="from kwik.crud.autocrud import _sort_query  # CV080\n",
    )


def test_message_on_a_removed_name(tmp_path: Path) -> None:
    """The message names the replacement, or says what the table does when there is none."""
    source = (
        "from kwik.crud.autocrud import _sort_query  # CV080\nfrom kwik.testing.fixtures import WorkerClient  # CV080\n"
    )
    replaced, gone = check(tmp_path, source)
    assert replaced.message == "`kwik.crud.autocrud._sort_query` is removed in 2.0: `kwik.crud.sort_query` replaces it"
    assert replaced.fix == "use `kwik.crud.sort_query`"
    assert (replaced.severity, replaced.family) == ("edit", "conversion")
    assert gone.message == (
        "`kwik.testing.fixtures.WorkerClient` is removed in 2.0: Replaced by the checks the client fixture runs"
    )
    assert gone.fix == report_state.OWN_CLIENT


REQUESTS = """import pytest
pytest_plugins = ("kwik.testing.fixtures",)
@pytest.fixture
def other_client(session, _kwik_worker_clients):  # CV080
    with _kwik_worker_clients.worker_client(made).bind(session) as test_client: yield test_client
@pytest.fixture
def through(other_client): return other_client
def test_two(
    session,
    _kwik_worker_clients,  # CV080
): ...
@pytest.mark.usefixtures("_kwik_worker_clients")
def test_three(): ...  # CV080
def test_four(through, _sort_query): ...
class TestOwn:
    @pytest.fixture
    def _kwik_worker_clients(self): ...
    def test_five(self, _kwik_worker_clients): ...
def helper(_kwik_worker_clients): ...
"""


def test_removed_fixture_that_a_test_requests(tmp_path: Path) -> None:
    """Nothing is imported for it: the entry stands where it is requested, and names what 2.0 has for it."""
    entry, *_ = check(tmp_path, "", REQUESTS)
    assert entry.message == "`_kwik_worker_clients` is removed in 2.0: Internal; removed with WorkerClient"
    assert entry.fix == report_state.OWN_CLIENT
    of_test = "where `session` is the fixture of that name"
    refresh = "What `session` holds is not read again after a request, so `await session.refresh(x)`"
    for name in ("LifespanTask(app)", "bind_app_sessions(app, session)", "KwikClient(app)", of_test, refresh):
        assert name in entry.fix


CONFTEST = """from kwik.testing.fixtures.worker_client import auth_store, kwik_app  # CV080 CV080
from kwik.testing.fixtures.worker_client import client  # CV080
from kwik.testing.fixtures import worker_client
allowed = worker_client.kwik_allowed_thread_prefixes  # CV080
"""


def test_fixtures_that_a_conftest_imports_from_the_module_that_2_0_emptied(tmp_path: Path) -> None:
    """Each import is reported with the path that stays; a parameter with the name of the fixture is not."""
    write(tmp_path / "tests/conftest.py", CONFTEST)
    entries = check(tmp_path, "", "def test_a(client, kwik_app, auth_store):\n    client.get('/')\n")
    names = ("auth_store", "kwik_app", "client", "kwik_allowed_thread_prefixes")
    assert [entry.fix for entry in entries] == [f"use `kwik.testing.fixtures.{name}`" for name in names]


def test_removed_names_of_an_overlay(tmp_path: Path) -> None:
    """An overlay of the table may remove modules and methods too."""
    rows = [
        symbol_row("lib.old", kind="module", fate="removed", replacement="lib.new"),
        symbol_row("lib.tools.Tool", kind="class", fate="unchanged"),
        symbol_row("lib.tools.Tool.run", kind="method", fate="removed"),
    ]
    write(tmp_path / "lib.toml", "".join(rows))
    source = (
        "import lib.old  # CV080\nimport lib.older\nfrom lib import old, other  # CV080\n"
        "from lib.old import one, two  # CV080\nfrom lib.old.deep import three  # CV080\n"
        "from lib.tools import Tool\ndef f(tool: Tool):\n    tool.run()  # CV080\n    tool.walk()\n"
    )
    entries = check(tmp_path, source, tool=f'{TOOL}manifest_overlays = ["lib.toml"]\n')
    assert [entry.message for entry in entries][-1] == "`lib.tools.Tool.run` is removed in 2.0"


def test_kwik_itself_has_its_own_names(tmp_path: Path) -> None:
    """In a project that defines the names of kwik, its definitions count and not the table."""
    write(tmp_path / "src/kwik/crud/autocrud.py", "def _sort_query(): ...\n")
    for package in ("kwik", "kwik/crud"):
        write(tmp_path / f"src/{package}/__init__.py", "")
    check(
        tmp_path, "from kwik.crud import autocrud\nfrom kwik.crud.autocrud import _sort_query\nautocrud._sort_query()\n"
    )


def test_the_fixtures_of_kwik_itself(tmp_path: Path) -> None:
    """A fixture that 2.0 removes is one of the project there."""
    source = "import pytest\n@pytest.fixture\ndef _kwik_worker_clients(): ...\n"
    write(tmp_path / "src/kwik/testing/fixtures/worker_client.py", source)
    for package in ("kwik", "kwik/testing"):
        write(tmp_path / f"src/{package}/__init__.py", "")
    fixtures = "from kwik.testing.fixtures.worker_client import _kwik_worker_clients\n"
    write(tmp_path / "src/kwik/testing/fixtures/__init__.py", fixtures)
    check(tmp_path, "", "pytest_plugins = ('kwik.testing.fixtures',)\ndef test_a(_kwik_worker_clients): ...\n")


# -- legacy queries --------------------------------------------------------------------------------------------

DB = "def get_db():\n    session = create_session(eng2)\n    yield session\neng2 = create_engine()\n"


@pytest.mark.parametrize(
    "source",
    [
        f"{GET}def route(session: Session):\n    return session.query(1).all()  # CV039\n",
        f"{GET}def route(session: Session):\n    session.scalar(1)\n    return session.query(1).all()  # CV039\n",
        (
            f"{GET}def route(ctx: Context):\n    return (\n        ctx.session\n        .query(1)  # CV039\n"
            "        .all()\n    )\n"
        ),
        (
            f"def find(session: Session):\n    return session.query(1)  # CV039\n{GET}def route(session: Session):\n"
            "    return find(session)\n"
        ),
        f"{GET}def route(session: Session):\n    return [session.query(i) for i in (1, 2)]  # CV039\n",
        f"{GET}async def route(session: Session):\n    return session.query(1)  # CV039\n",
        # The query is what keeps the function, and with it the factory, from being converted.
        f"{DB}{GET}def route(session: Session = Depends(get_db)):\n    return session.query(1).all()  # CV039\n",
        (
            f"{DB}{GET}def route(session: Session = Depends(get_db)):\n    session.scalar(1)\n"
            "    session.query(1)  # CV039\n"
        ),
        f"{GET}def route():\n    session = create_session(create_engine())\n    return session.query(1)  # CV039\n",
        (
            f"local = create_session_factory(create_engine())\n{GET}def route():\n    with local() as session:\n"
            "        session.scalar(1)\n        session.query(1)  # CV039\n"
        ),
        # Outside of any function, or where nothing leads to it, on what becomes async.
        (
            f"local = create_session_factory(create_engine())\n{GET}def route():\n    return local().scalar(1)\n"
            "local().query(1)  # CV039\n"
        ),
        # The session is a sync one, or nothing says that it is a session.
        f"{GET}def route():  # CV021\n    with Session(eng) as session:\n        return session.query(1)\n",
        (
            f"{GET}async def route(session: Session):\n    await session.run_sync(lambda session: session.query(1))\n"
            "    await session.run_sync(lambda s: s.query(1))\n"
        ),
        (
            f"def read(session: Session):\n    return session.query(1)\n{GET}async def route(session: Session):\n"
            "    return await session.run_sync(read)\n"
        ),
        f"{GET}def route(data):\n    return data.query(1)\n",
        f"class Search:\n    def query(self, x): ...\n{GET}def route(data: Search):\n    return data.query(1)\n",
        f"{GET}def route(session: Session):\n    return session.query\n",
        "def upgrade(connection: sqlalchemy.Connection, session: Session):\n    return session.query(1)\n",
    ],
)
def test_query_on_a_session_that_becomes_async(tmp_path: Path, source: str) -> None:
    """``.query(...)`` is reported on the sessions of what runs in the event loop, converted or not."""
    check(tmp_path, source)


def test_query_in_a_function_that_stays_sync(tmp_path: Path) -> None:
    """In code of the sync side the query still works, and a function that no setting names is reported as such."""
    kept = "def main(session: Session):\n    return session.query(1).all()\n"
    table = "def one(session: Session):  # CV021\n    return session.query(1).all()\n"
    check(tmp_path, "from app.kept import main\n", kept=kept, table=table)


def test_query_on_what_code_that_stays_sync_shares(tmp_path: Path) -> None:
    """The analysis reports that such code uses the session of async code; a task of Celery has rules of its own."""
    source = (
        f"shared = create_session(create_engine())\n{GET}def route():\n    shared.scalar(1)\n"
        "    return shared.query(1)  # CV039\n"
        "from celery import shared_task\n@shared_task\ndef task():\n    return shared.query(1)\n"
    )
    kept = "from app.m import shared\ndef main():\n    return shared.query(1)\n"
    check(tmp_path, source, kept=kept)


@pytest.mark.parametrize(
    ("route", "codes"),
    [
        ("route():  # CV021\n    return make().query(1)", []),
        # The analysis reports the factory for this one.
        ("route():\n    session = make()\n    session.query(1)\n    return session.get(Book, 1).shelf", ["CV020"]),
    ],
)
def test_session_that_code_which_stays_sync_makes(tmp_path: Path, route: str, codes: list[str]) -> None:
    """Its factory is not rewritten, so the session of the route that gets it stays a sync one."""
    source = f"from app.kept import make\nfrom app.models import Book\n{GET}def {route}\n"
    kept = "def make() -> Session:\n    return create_session(create_engine())\ndef main():\n    make()\n"
    analysis = analysed(tmp_path, source, kept=kept, models=MODELS)
    assert [entry.code for entry in analysis.entries] == codes
    assert [entry.code for entry in entries_of(analysis)] == EXPECTED_CODE.findall(source)


def test_query_in_a_test(tmp_path: Path) -> None:
    """The session of kwik's fixture becomes async too; the sync one does not."""
    tests = (
        "def test_one(session):\n    assert session.query(1).all()  # CV039\n"
        "def test_two(sync_session):\n    assert sync_session.query(1).all()\n"
    )
    check(tmp_path, LOAD, tests)


def test_message_on_a_query(tmp_path: Path) -> None:
    """The entry names the session, and the command that translates queries."""
    [entry] = check(tmp_path, f"{GET}def route(session: Session):\n    return session.query(1).all()  # CV039\n")
    assert (
        entry.message
        == "`session.query(...)` in `app.m.route`: the session becomes an `AsyncSession`, which has no `query`"
    )
    assert entry.fix == "write it with `select(...)`, as `kwik-migrate prepare query` does, and convert again"
    assert (entry.severity, entry.family) == ("edit", "prepare")


# -- functions that stay sync ----------------------------------------------------------------------------------

BODIES = [
    "session.scalar(1)",
    "session.commit()",
    "session.query(1)",
    "session.bulk_save_objects([])",
    "return [session.get(1, i) for i in (1, 2)]",
    "return made(lambda: session.scalar(1))",
    "with session.begin():\n        ...",
    "with session:\n        ...",
    "with create_session(eng) as other:\n        made(other)",
    "with session_scope(session=session):\n        ...",
    "with Session(eng) as other:\n        made(other)",
]


@pytest.mark.parametrize("body", BODIES)
def test_function_that_stays_sync_and_uses_a_session(tmp_path: Path, body: str) -> None:
    """It is reported once when it does with a session what an async one would await, unless a setting names it."""
    kept = f"def main(session: Session):\n    {body}\n    session.flush()\n"
    check(tmp_path, "", kept=kept, table=f"def one(session: Session):  # CV021\n    {body}\n    session.flush()\n")


@pytest.mark.parametrize(
    "body",
    [
        "return 1",
        "session.add(1)",
        "return session.info",
        "session = create_session(create_engine())\n    helper(session)",
        "with open('x') as session:\n        session.read()",
        "with eng.connect() as connection:\n        connection.execute(1)",
        "engine = create_engine()\n    with engine.connect() as connection:\n        connection.execute(1)",
        "made(lambda session: session.scalar(1))",
    ],
)
def test_function_that_stays_sync_and_awaits_nothing_of_a_session(tmp_path: Path, body: str) -> None:
    """What works with either session is not reported, nor what is no session."""
    check(tmp_path, "", kept=f"def helper(session: Session): ...\ndef main(session: Session):\n    {body}\n")


@pytest.mark.parametrize(
    "source",
    [
        # Reached only through a table or a variable, or by nothing.
        "def one(session: Session):  # CV021\n    session.scalar(1)\nSTEPS = (one,)\n",
        "def one(ctx: Context):  # CV021\n    ctx.session.scalar(1)\nstep = one\ndef run():\n    step()\n",
        (
            "class Job:\n    def __init__(self, session: Session):\n        self.session = session\n"
            "    def run(self):  # CV021\n        self.session.scalar(1)\n"
        ),
        "def outer(session: Session):\n    def inner():  # CV021\n        session.scalar(1)\n    return inner\n",
        # The session is a sync one for certain.
        "def one():  # CV021\n    session = Session(eng)\n    session.scalar(1)\n",
        f"{GET}def route():  # CV021\n    with Session(eng) as session:\n        session.scalar(1)\n",
        "def given(session: Session):  # CV021\n    session.scalar(1)\ndef one():\n    given(Session(eng))\n",
        # What is given a session of ``run_sync`` or of an event is as it has to be.
        (
            "def read(session: Session):\n    return helper(session)\ndef helper(session: Session):\n"
            "    return session.scalar(1)\nasync def go(session: Session):\n    await session.run_sync(read)\n"
        ),
        "@event.listens_for(Session, 'after_flush')\ndef after(session: Session, ctx):\n    session.scalar(1)\n",
        (
            "@event.listens_for(Session, 'after_flush')\ndef after(session, ctx):  # CV021\n"
            "    with Session(eng) as other:\n"
            "        other.scalar(1)\n"
        ),
        (
            "async def go(session: Session):\n    await session.run_sync(lambda lent: helper(lent))\n"
            "def helper(session: Session):\n    return session.scalar(1)\n"
        ),
        # The same helper, which code that stays sync calls too.
        (
            "from app.kept import main\ndef read(session: Session):\n    return helper(session)\n"
            "async def go(session: Session):\n    await session.run_sync(read)\n"
            "def helper(session: Session):  # CV021\n    return session.scalar(1)\n"
        ),
        # Converted, or async already.
        f"{GET}def route(session: Session):\n    session.scalar(1)\n",
        "async def one(session: Session):\n    await session.scalar(1)\n",
        "async def one():\n    with Session(eng) as session:\n        session.scalar(1)\n",
        # It works on a sync connection.
        (
            "def upgrade(connection: sqlalchemy.Connection, session: Session):\n    session.scalar(1)\n"
            "    def inner():\n        session.scalar(2)\n"
        ),
        # Not in a function.
        "with Session(eng) as session:\n    session.scalar(1)\n",
    ],
)
def test_which_functions_stay_sync(tmp_path: Path, source: str) -> None:
    """The functions that are neither converted nor async, unless what they get is a sync session as it has to be."""
    kept = "def main():\n    from app.m import helper\n    helper(create_session(create_engine()))\n"
    check(tmp_path, source, kept=kept if "app.kept" in source else "")


def test_function_with_a_session_that_is_an_async_one_elsewhere(tmp_path: Path) -> None:
    """What the special rewrites say nothing of counts: a query, what ``with`` enters, and all of code that is kept."""
    lacks, given = "ctx.session.bulk_save_objects([])", "return ctx.session.begin()"
    source = (
        "def one(ctx: Context):  # CV021\n    return ctx.session.query(1)\n"
        "def two(ctx: Context):  # CV021\n    with ctx.session.begin():\n        ...\n"
        f"def three(ctx: Context):\n    {given}\nSTEPS = (one, two, three)\n"
        f"{GET}def route():  # CV021\n    Session(eng).bulk_save_objects([])\n"
    )
    kept = f"def main(ctx: Context):  # CV021\n    {lacks}\ndef begun(ctx: Context):  # CV021\n    {given}\n"
    check(tmp_path, source, kept=kept)


def test_function_that_a_module_which_stays_sync_calls(tmp_path: Path) -> None:
    """Code of a module that stays sync counts as a caller, also outside of any function."""
    source = (
        "async def go(session: Session):\n    await session.run_sync(helper)\n"
        "def helper(session: Session):  # CV021\n    return session.scalar(1)\n"
    )
    check(tmp_path, source, kept="from app.m import helper\nhelper(create_session(create_engine()))\n")


@pytest.mark.parametrize(
    ("source", "codes"),
    [
        (
            (
                f"def shared(session: Session):\n    session.scalar(1)\n{GET}def route(session: Session):\n"
                "    shared(session)\n"
            ),
            ["CV020"],
        ),
        (
            (
                f"{LOAD}def main(session: Session):\n    session.scalar(1)\n    load()\n"
                "if __name__ == '__main__':\n    main()\n"
                "if __name__ == '__main__':\n    load()\n"
            ),
            ["CV022"],
        ),
        (
            (f"class H(Hook):\n    def emit(self, session: Session):\n        session.scalar(1)\n        {KWIK}\n"),
            ["CV031"],
        ),
        (
            (
                f"class Item:\n    @property\n    def size(self):\n        {KWIK}\n"
                "        return self.session.scalar(1)\n"
                "    session: Session\n"
            ),
            [],
        ),
        (
            (
                "local = create_session_factory(create_engine())\n"
                f"{GET}def route():\n    return local().scalar(1)\ndef go():\n    return local().scalar(1)\n"
            ),
            ["CV022"],
        ),
    ],
)
def test_function_with_a_finding_of_the_analysis(tmp_path: Path, source: str, codes: list[str]) -> None:
    """A function has one finding: the analysis says more of these, or a call in them is reported as ``CV030``."""
    kept = "from app.m import shared\ndef main():\n    shared(create_session(create_engine()))\n"
    analysis = analysed(tmp_path, source, kept=kept if "shared" in source else "")
    assert [entry.code for entry in analysis.entries] == codes
    assert entries_of(analysis) == []


def test_tasks_of_celery(tmp_path: Path) -> None:
    """A task is reported by its own rules, which say what to do with all that only this task leads to."""
    source = (
        "from celery import shared_task\n@shared_task\ndef task(i):\n"
        "    with create_session(create_engine()) as session:\n"
        "        helper(session)\n        session.commit()\ndef helper(session: Session):\n"
        "    session.scalar(1)\n"
    )
    check(tmp_path / "reported", source)
    # One that needs nothing has no entry, but for what uses a sync session there.
    source = (
        "from celery import shared_task\n@shared_task\ndef task(i):\n    helper()\n"
        "def helper():  # CV021\n    with Session(eng) as session:\n        session.scalar(1)\n"
    )
    [entry] = check(tmp_path / "untouched", source)
    assert entry.message.endswith("only tasks of Celery that stay sync lead to it")


def test_sync_test_of_what_run_sync_runs(tmp_path: Path) -> None:
    """A test that stays sync says nothing of the function that it calls."""
    source = (
        "def read(session: Session):\n    return session.scalar(1)\n"
        "async def go(session: Session):\n    await session.run_sync(read)\n"
    )
    tests = (
        "import unittest\nfrom app.m import read\nclass ReadTest(unittest.TestCase):\n"
        "    def test_read(self):\n        read(Session(eng))\n"
    )
    check(tmp_path, source, tests)


def test_function_that_the_bridge_runs(tmp_path: Path) -> None:
    """It works on the sync session inside the async one, like one that ``run_sync`` runs."""
    source = (
        "from kwik import bridge\nfrom kwik.bridge import call_sync\nasync def go(session: Session):\n"
        "    await bridge.call_sync(session, one, session.sync_session)\n"
        "    await call_sync(session, partial(two, 1), session.sync_session)\n"
        "    await call_sync(session, made, both)\n"
        "def one(session: Session):\n    session.scalar(1)\n    deep(session)\n"
        "def deep(session: Session):\n    session.scalar(1)\n"
        "def two(i, session: Session):\n    session.scalar(i)\n"
        "def three(session: Session):  # CV021\n    session.scalar(1)\n"
        "def both(session: Session):  # CV021\n    session.scalar(1)\n"
    )
    tests = (
        "from kwik.bridge import call_sync\nasync def test_it(session):\n    def run(own: Session):\n"
        "        own.scalar(1)\n    await call_sync(session, run, session.sync_session)\n"
    )
    check(tmp_path, source, tests)


@pytest.mark.parametrize(
    ("given", "parameters", "use"),
    [
        ("work, session, 1", "own: Session, i", "own"),
        ("work, i=1, own=session", "i, own: Session", "own"),
        ("partial(work, session), 1", "own: Session, i", "own"),
        ("partial(work, own=session), 1", "i, own: Session", "own"),
        ("work, ctx, 1", "ctx: Context, i", "ctx.session"),
        ("work, ctx.session, 1", "own: Session, i", "own"),
    ],
)
@pytest.mark.parametrize("other", ["", "    await call_sync(session, work, session.sync_session, 1)\n"])
def test_function_in_the_bridge_that_is_handed_the_async_session(
    tmp_path: Path, given: str, parameters: str, use: str, other: str
) -> None:
    """It works on that one, whose coroutines nothing awaits there, whatever another call hands to it."""
    source = (
        f"from kwik.bridge import call_sync\nasync def go(session: Session, ctx: Context):\n"
        f"    await call_sync(session, {given})\n{other}"
        f"def work({parameters}):  # CV021\n    {use}.flush()\n    deep({use})\n"
        "def deep(session: Session):  # CV021\n    session.scalar(1)\n"
    )
    check(tmp_path, source)


def test_function_in_the_bridge_that_waits_for_the_async_session(tmp_path: Path) -> None:
    """What it waits for is a coroutine of that session, which is right; what else it does with it is not."""
    source = (
        "from kwik.bridge import call_sync, wait\nasync def go(session: Session, ctx: Context):\n"
        "    await call_sync(session, one, ctx)\n    await call_sync(session, two, session)\n"
        "def one(ctx: Context):\n    wait(ctx.session.flush())\n"
        "def two(session: Session):  # CV021\n    wait(session.flush())\n    session.scalar(1)\n"
        "class H(Hook):\n    def emit(self, ctx: Context):\n        x = ctx.session.scalar(1)\n        wait(x)\n"
    )
    check(tmp_path, source)


def test_code_of_tests_that_stays_sync(tmp_path: Path) -> None:
    """A test with a sync session is as it has to be; a helper that nothing calls is not."""
    tests = (
        "def count(session: Session):\n    return session.scalar(1)\n"
        "def test_one(sync_session):\n    assert count(sync_session)\n    sync_session.commit()\n"
        "def test_two(sync_engine):\n    with Session(sync_engine) as session:\n        session.scalar(1)\n"
        "def test_three(session):\n    session.scalar(1)\n"
        "def left(session: Session):  # CV021\n    session.scalar(1)\n"
    )
    check(tmp_path, LOAD, tests)


@pytest.mark.parametrize(
    ("source", "reason", "fix"),
    [
        ("", "the `keep_sync` setting keeps it sync", "OWN"),
        ("from app.kept import main\nhelper = main\n", "the `keep_sync` setting keeps it sync", "OWN"),
        # A session of its own, with an engine of SQLAlchemy or of kwik; and one given besides it.
        *(
            (
                f"class H(Hook):\n    def emit(self, given: Session):  # CV021\n        {body}\n",
                "a library calls it without awaiting it",
                fix,
            )
            for body, fix in (
                ("Session(eng).scalar(1)", "NOTHING"),
                ("with Session(eng) as session:\n            session.scalar(1)", "NOTHING"),
                ("create_session(create_engine()).scalar(1)", "NOTHING"),
                ("with create_session(create_engine()) as session:\n            made(session)", "NOTHING"),
                ("Session(eng).scalar(1)\n        given.scalar(1)", "OWN"),
            )
        ),
        (
            "class H(Hook):\n    def emit(self, session: Session):  # CV021\n        session.scalar(1)\n",
            "a library calls it without awaiting it",
            "OWN",
        ),
        (
            (
                "class H(Hook):\n    def emit(self, session: Session):\n        go(session)\n"
                "def go(session: Session):  # CV021\n    session.scalar(1)\n"
            ),
            "it is reached from `app.m.H.emit`, which stays sync",
            "OWN",
        ),
        (
            "def go(session: Session):  # CV021\n    session.scalar(1)\ndef by_hand():\n    go(Session(eng))\n",
            "`app.m.by_hand` gives it, or what calls it, a sync session",
            "NOTHING",
        ),
        (
            (
                "class Item:\n    session: Session\n    @property\n    def size(self):  # CV021\n"
                "        return self.session.scalar(1)\n"
            ),
            "it cannot await (property)",
            "OWN",
        ),
        (f"{GET}def route():  # CV021\n    Session(eng).scalar(1)\n", "its session is a sync one", "NOTHING"),
        (
            "def one(session: Session):  # CV021\n    session.scalar(1)\n",
            "nothing in sight runs it in the event loop",
            "BOTH",
        ),
        (
            "def one():  # CV021\n    Session(eng).scalar(1)\n",
            "nothing in sight runs it in the event loop",
            "ROOT",
        ),
    ],
)
def test_message_on_a_function_that_stays_sync(tmp_path: Path, source: str, reason: str, fix: str) -> None:
    """The entry says what the function does with the session, and why it stays sync."""
    fixes = {
        "OWN": "give it a sync engine or session of its own: it cannot use one of the async code",
        "BOTH": "add it to `async_roots` when async code runs it, or give it a sync engine or session of its own",
        "ROOT": "add it to `async_roots` when async code runs it: its session needs no change while it stays sync",
        "NOTHING": "its session needs no change while it stays sync",
    }
    kept = "" if "CV021" in source else "def main(ctx: Context):  # CV021\n    ctx.session.scalar(1)\n"
    [entry] = check(tmp_path, source, kept=kept)
    assert entry.message.endswith(f": {reason}")
    assert entry.fix == fixes[fix]
    assert (entry.severity, entry.family) == ("review", "conversion")


@pytest.mark.parametrize(
    "body",
    [
        "with app.state.SessionLocal() as session:\n            session.scalar(1)",
        "session = app.state.SessionLocal()\n        session.scalar(1)",
        "return app.state.SessionLocal().query(1)",
        "Session(eng).scalar(1)\n        app.state.SessionLocal().scalar(1)",
    ],
)
def test_function_that_stays_sync_with_a_session_of_the_application(tmp_path: Path, body: str) -> None:
    """
    Its factory makes async sessions in 2.0, wherever it is called: such a session is none of the function's own.

    The entry of the function says all there is to say of the read of the factory.
    """
    [entry] = check(tmp_path, f"class H(Hook):\n    def emit(self, app):  # CV021\n        {body}\n")
    assert entry.fix == "give it a sync engine or session of its own: it cannot use one of the async code"


@pytest.mark.parametrize(
    ("body", "fix"),
    [
        ("made(Context(session=session, user=None))", OTHER_OBJECT),
        ("return Context(session, None)", OTHER_OBJECT),
        ("return NoUserCtx(session=session, user=None)", OTHER_OBJECT),
        ("return Context[None](session=session, user=None)", OTHER_OBJECT),
        ("return Context(session=create_session(create_engine()), user=None)", OTHER_OBJECT),
        ("with session_scope(eng) as s:\n        made(Context(session=s, user=None))", OTHER_OBJECT),
        # What it does with the session itself is right, or needs one of its own as well.
        ("session = Session(eng)\n    session.scalar(1)\n    made(Context(session, None))", OTHER_OBJECT),
        ("session.scalar(1)\n    made(Context(session, None))", f"{OWN_SESSION}; {OTHER_OBJECT}"),
    ],
)
def test_context_in_a_function_that_stays_sync(tmp_path: Path, body: str, fix: str) -> None:
    """In 2.0 a context refuses a sync session, so the function has an entry that says what to give in its place."""
    kept = f"from kwik.crud import NoUserCtx\ndef main(session: Session):  # CV027\n    {body}\n"
    [entry] = check(tmp_path, "", kept=kept)
    assert (entry.severity, entry.family) == ("edit", "conversion")
    assert "makes a `Context`, which refuses a sync session in 2.0: the `keep_sync` setting" in entry.message
    assert entry.fix == fix


@pytest.mark.parametrize(
    ("source", "kept"),
    [
        # Its session is an async one, or nothing says which it is.
        (f"{GET}def route(session: Session):\n    return Context(session, None)\n", ""),
        ("def get_context(session: Session):\n    return Context(session, None)\n", ""),
        # It has the entry for the coroutine that gets the context.
        ("", f"def main(session: Session):\n    {KWIK.replace('None', 'Context(session, None)')}\n"),
        ("", "class Context: ...\ndef main(session: Session):\n    made(Context(session, None))\n"),
        # What it is given is no session.
        ("", "class Fake: ...\ndef main():\n    made(Context(Fake(), None), Context(session=None, user=None))\n"),
    ],
)
def test_context_that_is_right_or_reported(tmp_path: Path, source: str, kept: str) -> None:
    """It gets no entry of its own."""
    check(tmp_path, source, kept=kept)


def test_context_on_a_sync_session_in_async_code(tmp_path: Path) -> None:
    """There it is reported as well: the session is a sync one for certain."""
    source = f"{GET}def route():  # CV027\n    return made(Context(Session(eng), None))\n"
    [entry] = check(tmp_path, source)
    assert entry.fix == OTHER_OBJECT


def test_context_on_a_session_whose_factories_stay_sync(tmp_path: Path) -> None:
    """Nothing async uses what they make, so it is a sync one also where no setting keeps the function sync."""
    source = "def nightly():  # CV027\n    s = create_session(create_engine(1))\n    made(Context(s, None))\n"
    [entry] = check(tmp_path, source)
    assert entry.fix == OTHER_OBJECT


OWN_FACTORY = "from sqlalchemy.orm import sessionmaker\nOwn = sessionmaker(eng)\n"
LENT_OWN = (
    f"{OWN_FACTORY}@contextmanager\ndef lent():  # CV021\n    s = Own()\n    yield s\n    s.commit()\n"
    "def make():\n    return Own()\n"
)
GIVEN = "def given():  # CV021\n    s = Own()\n    yield s\n    s.commit()\n"
OF_SCRIPT = KWIK.replace("None", "ctx")


@pytest.mark.parametrize(
    ("body", "source"),
    [
        ("with lent() as s:\n        ctx = Context(s, None)  # CV027\n        {}\n", "it gets one from `app.m.lent`"),
        ("s = Own()\n    ctx = Context(session=s, user=None)  # CV027\n    {}\n", "it gets one from `app.m.Own`"),
        ("ctx = Context(make(), None)  # CV027\n    {}\n", "it gets one from `app.m.make`"),
        ("ctx = Context(next(given()), None)  # CV027\n    {}\n", "it gets one from `app.m.given`"),
        ("s = next(given())\n    ctx = Context(s, None)  # CV027\n    {}\n", "it gets one from `app.m.given`"),
        ("for s in given():\n        ctx = Context(s, None)  # CV027\n        {}\n", "it gets one from `app.m.given`"),
        ("ctx = Context(Session(eng), None)  # CV027\n    {}\n", "`Session(eng)` is one"),
        ("with create_session(eng) as s:\n        ctx = Context(s, None)  # CV027\n        {}\n", "`s` is one"),
    ],
)
def test_context_on_a_sync_session_of_a_script_that_is_converted(tmp_path: Path, body: str, source: str) -> None:
    """The function is a coroutine for what it does with the context, which refuses the session; its source is named."""
    script = f"def main():\n    {body.format(OF_SCRIPT)}"
    entries = check(tmp_path, f"{LENT_OWN}{GIVEN}{script}if __name__ == '__main__':\n    main()\n")
    [entry] = [one for one in entries if one.code == "CV027"]
    assert (entry.severity, "stays sync" in entry.message) == ("edit", False)
    assert entry.message.endswith(f"refuses a sync session in 2.0: {source}")
    for one in (entry for entry in entries if entry.code == "CV021"):
        is_named = one.message.partition(" ")[0] in source
        assert (one.severity == "edit", "`app.m.main` needs an async one of it" in one.message) == (is_named, is_named)
        assert ("create_async_session_factory" in (one.fix or "")) == is_named


OF_EITHER = "def count(s):\n    s.scalar(1)  # CV022\n    s.close()\ndef count_in(s):\n    count(s)\n"
COUNTED = f"{GET}def route(session: Session):\n    count(session)\n"


@pytest.mark.parametrize(
    ("code", "sources"),
    [
        ("def main():\n    with lent() as s:\n        count(s)\n", "`app.m.lent`"),
        ("def main():\n    count(make())\n", "`app.m.make`"),
        ("def main():\n    s = Own()\n    count(s)\n", "`app.m.Own`"),
        ("def main():\n    count_in(make())\n", "`app.m.make`"),
        (f"{GET}def other(s=Depends(given)):\n    count(s)\n", "`app.m.given`"),
        ("def main():\n    count(make())\n    with lent() as s:\n        count(s)\n", "`app.m.lent` and `app.m.make`"),
        ("def main():\n    count(next(given()))\n", "`app.m.given`"),
        ("def main():\n    made = given()\n    for s in made:\n        count(s)\n", "`app.m.given`"),
        ("def main():\n    with Own.begin() as s:\n        count(s)\n", "`app.m.Own`"),
        ("ALL = {'a': count}\ndef main(kind):\n    ALL[kind](make())\n", "`app.m.make`"),
        ("def main():\n    count(Session(eng))\n", None),
    ],
)
def test_an_object_of_either_kind_names_where_the_sync_one_is_from(
    tmp_path: Path, code: str, sources: str | None
) -> None:
    """There the correction begins: what gives it has an edit, and not that its session needs no change."""
    source = f"{LENT_OWN}{GIVEN}{OF_EITHER}{COUNTED}{code}"
    entries = [*analysed(tmp_path, source).entries, *check(tmp_path, source.replace("  # CV022", ""))]
    [mixed] = [one for one in entries if one.code == "CV022"]
    says = "a sync one from one of its sources, and an async one from another"
    says = says if sources is None else f"a sync one from {sources}, and an async one from another source"
    assert mixed.message.endswith(f"without awaiting: the object is {says}")
    edits = {one.message.split("`")[1]: one for one in entries if one.code == "CV021" and one.severity == "edit"}
    assert edits.keys() == {name for name in ("app.m.lent", "app.m.given") if f"`{name}`" in (sources or "")}
    for one in edits.values():
        assert one.message.endswith(", and `app.m.count` gets an async one as well")
        assert "create_async_session_factory" in (one.fix or "")


def test_an_object_of_a_class_in_a_table_names_where_the_sync_one_is_from(tmp_path: Path) -> None:
    """The entry is that of the code that makes one with an async session."""
    source = (
        f"{LENT_OWN}class Csv:\n    def __init__(self, db):\n        self.db = db\n    def export(self):\n"
        "        self.db.scalar(1)\nALL = {'a': Csv}\n"
        "def main():\n    with lent() as s:\n        Csv(s).export()\n"
        f"{GET}def route(session: Session, kind: str):\n    ALL[kind](session).export()\n"
    )
    [mixed] = [one for one in analysed(tmp_path, source).entries if one.code == "CV022"]
    assert mixed.message.endswith("; `app.m.main` makes one with a sync session, from `app.m.lent`")
    [lent] = check(tmp_path, source)
    assert (lent.severity, lent.message.endswith(", and `app.m.Csv` gets an async one as well")) == ("edit", True)


@pytest.mark.parametrize(
    "body",
    [
        # an async session, and a fake
        "async with create_async_session(eng) as s:\n        ctx = Context(s, None)\n        {}\n",
        "ctx = Context(made(), None)\n    {}\n",
        # one that is rewritten
        "with create_session(create_engine(1)) as s:\n        ctx = Context(s, None)\n        {}\n",
    ],
)
def test_context_of_a_script_that_is_right_or_reported(tmp_path: Path, body: str) -> None:
    """It gets no entry for the context."""
    source = f"from kwik.database import create_async_session\ndef main():\n    {body.format(OF_SCRIPT)}"
    check(tmp_path, f"{source}if __name__ == '__main__':\n    main()\n")


def test_other_reads_of_the_factory_in_a_function_that_stays_sync(tmp_path: Path) -> None:
    """They have their entry when the one of the function is about another session."""
    source = (
        "class H(Hook):\n    def emit(self, app, given: Session):  # CV021\n        given.scalar(1)\n"
        "        made(app.state.SessionLocal())  # CV036\n        return app.state.SessionLocal  # CV036\n"
        "    def on(self, app):  # CV021\n        get(app).scalar(1)\n"
        "def get(app):\n    return app.state.SessionLocal()  # CV036\n"
    )
    check(tmp_path, source)


def test_session_of_the_application_beside_one_that_is_given(tmp_path: Path) -> None:
    """The one that a caller gives is a sync one, and the other is not."""
    source = (
        "def work(app, given: Session):  # CV021\n    given.scalar(1)\n    app.state.SessionLocal().scalar(1)\n"
        "def start():\n    work(made, Session(eng))\n"
    )
    [entry] = check(tmp_path, source)
    assert entry.fix == "give it a sync engine or session of its own: it cannot use one of the async code"


def second_run(tmp_path: Path, **files: str) -> dict[str, Entry]:
    """Convert a project whose route uses ``app.m.engine``, and return the entries of a second run by their module."""
    app = f"engine = create_engine()\n{GET}def route():\n    create_session(engine).scalar(1)\n"
    sources = {f"src/app/{name}.py": HEADER + text for name, text in {"m": app, **files}.items()}
    write_files(tmp_path, sources | {"pyproject.toml": TOOL})
    config, manifest = Config.load(tmp_path), Manifest.load()
    for path, source in convert(tmp_path, config, manifest).sources.items():
        path.write_text(source)
    entries = convert(tmp_path, config, manifest).entries
    assert len(entries) == len(files)
    return {entry.path.stem: entry for entry in entries}


@pytest.mark.parametrize(
    "body",
    [
        "with create_session(engine) as session:\n    session.scalar(1)",
        "with Session(engine) as session:\n    session.scalar(1)",
        "create_session(bind=engine).scalar(1)",
        "given.scalar(1)\nSession(engine).scalar(1)",
        "sqlalchemy.orm.sessionmaker(engine)().scalar(1)",
        "class Own(Session): ...\nwith Own(engine) as session:\n    session.scalar(1)",
    ],
)
def test_session_on_an_engine_that_became_async(tmp_path: Path, body: str) -> None:
    """In a second run its function has the one entry of the engine, which does not say that all is well."""
    main = f"from app.m import engine\ndef main(given: Session):\n{indent(body, '    ')}\n"
    hook = f"from app.m import engine\nclass H(Hook):\n    def emit(self, given: Session):\n{indent(body, ' ' * 8)}\n"
    found = second_run(
        tmp_path,
        kept=main,
        script=f"{main}if __name__ == '__main__':\n    main(made)\n",
        pinned=f"{main}def start():\n    main(Session(eng))\n",
        hook=hook,
    )
    assert {name: entry.code for name, entry in found.items() if name in {"kept", "hook"}} == dict.fromkeys(
        ("kept", "hook"), "CV020"
    )
    assert {found[name].code for name in ("script", "pinned")} <= {"CV022", "CV030"}
    assert {found[name].fix for name in ("kept", "hook")} == {"give it a sync engine or session of its own"}


@pytest.mark.parametrize(
    ("made", "body"),
    [
        ("maker = sessionmaker(engine)\n", "with maker() as session:\n    session.scalar(1)"),
        ("class K:\n    make = sessionmaker(engine)\n", "K().make().scalar(1)"),
        ("", "make = app.state.SessionLocal\nwith make() as session:\n    session.scalar(1)"),
    ],
)
def test_session_of_a_factory_on_an_engine_that_became_async(tmp_path: Path, made: str, body: str) -> None:
    """The factory has the entry, if it is not that of the application, and its sessions are no sync ones either."""
    kept = f"from sqlalchemy.orm import sessionmaker\nfrom app.m import engine\n{made}"
    kept += f"def main(app):\n{indent(body, '    ')}\n"
    app = f"engine = create_engine()\n{GET}def route():\n    create_session(engine).scalar(1)\n"
    write_files(tmp_path, {"pyproject.toml": TOOL, "src/app/m.py": HEADER + app, "src/app/kept.py": HEADER + kept})
    config, manifest = Config.load(tmp_path), Manifest.load()
    for _ in range(2):
        result = convert(tmp_path, config, manifest)
        [entry] = [entry for entry in result.entries if entry.code == "CV021"]
        assert entry.fix == "give it a sync engine or session of its own: it cannot use one of the async code"
        for path, source in result.sources.items():
            path.write_text(source)


@pytest.mark.parametrize("use", ["made('on %s', engine)", "str(engine)", "asyncio.run(made(engine))"])
def test_async_engine_beside_a_session_on_a_sync_one(tmp_path: Path, use: str) -> None:
    """What else gets the engine says nothing of the session."""
    body = f"    {use}\n    with create_session(eng) as session:\n        session.scalar(1)\n"
    found = second_run(tmp_path, own=f"from app.m import engine\ndef main():\n{body}")
    assert (found["own"].fix or "").endswith("its session needs no change while it stays sync")


SCRIPT = "def main():\n    with create_session(eng) as session:\n        {}\nif __name__ == '__main__':\n    main()\n"
MANAGER = (
    "@contextmanager\ndef scope():\n    with create_session(engine) as session:\n        yield session\n"
    f"engine = create_engine(1)\n{GET}def route():\n    with scope() as session:\n        return session.scalar(1)\n"
)
MAIN = "def main():  # CV021\n    with create_session(eng) as session:\n"


@pytest.mark.parametrize(
    "source",
    [
        f"def store(session: Session):\n    {KWIK}\nALL = {{'a': store}}\n{SCRIPT.format("ALL['a'](session)")}",
        f"def store(session: Session):\n    {KWIK}\n{SCRIPT.format('for one in (store,):\n            one(session)')}",
        f"{MANAGER}def main():\n    with scope() as session:\n        session.scalar(1)\n",
        # Nothing asks for a change of these.
        (
            "def store(session: Session):  # CV021\n    session.scalar(1)\nALL = {'a': store}\n"
            f"{MAIN}        ALL['a'](session)\n"
        ),
        f"{MANAGER}{MAIN}        session.scalar(1)\n",
    ],
)
def test_a_function_that_the_entry_of_something_else_asks_to_change(tmp_path: Path, source: str) -> None:
    """It says to await there, so there is no other one that says that the session needs no change."""
    check(tmp_path, source)


# -- relationships that load lazily ----------------------------------------------------------------------------

MODELS = (
    "from kwik.models import Base, TimeStampsMixin\nfrom sqlalchemy import Computed, FetchedValue, ForeignKey, func\n"
    "from sqlalchemy.orm import DynamicMapped, Mapped, WriteOnlyMapped, column_property, mapped_column, relationship\n"
    "class Label(Base):\n    id: Mapped[int] = mapped_column(primary_key=True)\n    text: Mapped[str]\n"
    "    book: Mapped['Book'] = relationship(lazy=made)\n"
    "class Shelf(Base):\n    id: Mapped[int] = mapped_column(primary_key=True)\n    name: Mapped[str]\n"
    "    books: Mapped[list['Book']] = relationship()\n    label: Mapped[Label | None] = relationship()\n"
    "    log: DynamicMapped['Book'] = relationship()\n    archive: WriteOnlyMapped['Book'] = relationship()\n"
    "class Book(TimeStampsMixin, Base):\n    id: Mapped[int] = mapped_column(primary_key=True)\n"
    "    title: Mapped[str]\n"
    "    visits: Mapped[int]\n    shelf: Mapped[Shelf] = relationship()\n"
    "    labels: Mapped[list[Label]] = relationship(lazy='selectin')\n    other = relationship('Shelf')\n"
    "    added: Mapped[str] = mapped_column(default=func.now())\n"
    "    changed: Mapped[str] = mapped_column(onupdate=func.now())\n"
    "    marked: Mapped[str] = mapped_column(server_onupdate=FetchedValue())\n"
    "    size: Mapped[int] = mapped_column(Computed('1'))\n    upper = column_property(func.upper('title'))\n"
    "    plain: Mapped[str] = mapped_column(default=made)\n    LIMIT = 3\n    def text(self): ...\n"
    "class Novel(Book):\n    shelf: Mapped[Shelf] = relationship(lazy='joined')\n"
    "class Tale(Book): ...\nclass Volume(Base):\n    label: Mapped[Label] = relationship()\n"
    "    parts: Mapped[list['Part']] = relationship(back_populates='volume')\n"
    "    tags: Mapped[list['Tag']] = relationship(back_populates='volumes')\n    extra = relationship(made())\n"
    "class Part(Base):\n    volume: Mapped[Volume] = relationship(back_populates='parts')\n"
    "    next: Mapped['Part'] = relationship()\n    label: Mapped[Label] = relationship()\n"
    "class Tag(Base):\n    volumes: Mapped[list[Volume]] = relationship(back_populates='tags')\n"
    "class Case(Base):\n    label: Mapped[Label] = relationship()\n"
    "    card: Mapped['Card'] = relationship(back_populates='case')\n"
    "class Card(Base):\n    case_id: Mapped[int] = mapped_column(ForeignKey('cases.id'))\n"
    "    case: Mapped[Case] = relationship(back_populates='card')\n"
    "class Node(Base):\n    key: Mapped[int] = mapped_column(primary_key=True)\n"
    + "".join(f"    {name}: Mapped['Node'] = relationship()\n" for name in ("left", "right", "up"))
    + "class Link(Base):\n"
    + "".join(f"    to{i}: Mapped['Link'] = relationship()\n" for i in range(9))
)
CRUD = (
    "from kwik.crud import AutoCRUD, UserCtx\nfrom sqlalchemy.orm import joinedload, selectinload\n"
    "from app.models import Book, Shelf\n"
    "from sqlalchemy import select\n"
    "class BooksCRUD(AutoCRUD[UserCtx, Book, BaseModel, BaseModel, int]):\n"
    "    def get_titled(self, *, title, context: UserCtx):\n"
    "        return context.session.scalar(select(self.model).where(Book.title == title))\n"
    "    def get_with_shelf(self, *, context: UserCtx):\n"
    "        return context.session.scalars(select(Book).options(selectinload(Book.shelf))).all()\n"
    "    def get_cached(self) -> Book: ...\n"
    "class LoadedCRUD(BooksCRUD):\n    select_options = (selectinload(Book.shelf),)\n"
    "class PlainCRUD(LoadedCRUD):\n    select_options = made()\n"
    "class DeepCRUD(BooksCRUD):\n    select_options = (joinedload(Book.shelf),)\ndeep = DeepCRUD()\n"
    "books = BooksCRUD()\nloaded = LoadedCRUD()\nplain = PlainCRUD()\n"
    "@router.get('/all')\ndef use_all(ctx: UserCtx):\n    books.get_titled(title='x', context=ctx)\n"
    "    books.get_with_shelf(context=ctx)\n"
)
OBJECTS = (
    "from sqlalchemy import insert, select, text\nfrom sqlalchemy.orm import (\n"
    "    aliased, contains_eager, defaultload,\n"
    "    immediateload, joinedload, load_only, selectinload, subqueryload, undefer, Load\n)\n"
    "from app.crud import books, deep, loaded, plain\n"
    "from app.models import Book, Card, Case, Label, Link, Node, Novel, Shelf, Tale, Volume\n"
)
ROUTE = f"{GET}def route(session: Session, ctx: Context, flag: bool, given, stmt):\n    "


def check_body(tmp_path: Path, body: str, before: str = "") -> list[Entry]:
    """Assert that a route with this body has the entries its comments announce."""
    return check(tmp_path, f"{OBJECTS}{before}{ROUTE}{indent(body, '    ').strip()}\n", models=MODELS, crud=CRUD)


@pytest.mark.parametrize(
    "loaded",
    [
        "session.get(Book, 1)",
        "session.get(entity=Book, ident=1)",
        "session.get_one(Book, 1)",
        "session.scalar(select(Book))",
        "session.scalars(select(Book).where(Book.id == 1).order_by(Book.id)).one()",
        "session.scalars(statement=select(Book)).unique().first()",
        "session.scalars(select(Book)).all()[0]",
        "session.scalars(select(Book)).all()[1:][0]",
        "session.execute(select(Book)).scalar_one()",
        "session.execute(select(Book)).scalar_one_or_none()",
        "session.execute(select(Book)).scalars().one_or_none()",
        "session.execute(select(Book)).one()[0]",
        "session.execute(select(Shelf, Book)).one()[1]",
        "session.execute(select(Shelf, Book)).first().Book",
        "session.execute(select(Shelf).add_columns(Book)).all()[0][1]",
        "session.scalar(insert(Book).values(title='x').returning(Book))",
        "session.scalar(select(aliased(Book)))",
        "session.scalar(sqlalchemy.select(Book))",
        "session.scalar(select(Book).options(sqlalchemy.orm.with_loader_criteria(Book, True)))",
        "session.scalar(select(Book).options(selectinload(Book.other, recursion_depth=1)))",
        "ctx.session.get(Book, 1)",
        "books.get(entity_id=1, context=ctx)",
        "books.get_if_exist(entity_id=1, context=ctx)",
        "books.get_multi(context=ctx)[1][0]",
        "books.create(obj_in=1, context=ctx)",
        "books.update(entity_id=1, obj_in=1, context=ctx)",
        "books.get_titled(title='x', context=ctx)",
        "session.get(Book, 1) or given",
        "[*session.scalars(select(Book)), given][0]",
        "[book for book in {session.get(Book, 1)}][0]",
        "session.get(Book, 1) if flag else None",
        "next(iter(session.scalars(select(Book))))",
        "next((b for b in session.scalars(select(Book)) if b.title), None)",
        "next(iter(given), session.get(Book, 1))",
        "session.execute(select(Book)).unique().scalar_one()",
        "sorted(session.scalars(select(Book)), key=made)[0]",
        "max(session.scalars(select(Book)), key=made)",
        "max(session.get(Book, 1), session.get(Book, 2), key=made)",
        "list(session.scalars(select(Book)))[-1]",
        # With loader options that do not load the relationship.
        "session.get(Book, 1, options=[selectinload(Book.other)])",
        "session.scalar(select(Book).options(joinedload(Book.labels), load_only(Book.title)))",
        "session.scalar(select(Book).options(defaultload(Book.shelf).selectinload(Shelf.books)))",
        "session.scalar(select(Shelf, Book).options(selectinload(Shelf.books))) and session.get(Book, 1)",
    ],
)
def test_lazy_relationship_of_an_object_loaded_here(tmp_path: Path, loaded: str) -> None:
    """A read of a lazy relationship is reported wherever the object is loaded, when nothing loads the relationship."""
    check_body(tmp_path, f"book = {loaded}\nmade(book.title, book.labels)\nreturn book.shelf  # CV045")
    (tmp_path / "direct").mkdir()
    check_body(tmp_path / "direct", f"return ({loaded}).shelf  # CV045")


@pytest.mark.parametrize(
    "loaded",
    [
        "session.get(Book, 1, options=[selectinload(Book.shelf)])",
        "session.get(Book, 1, options=[selectinload(given.shelf)])",
        "session.get(Book, 1, options=[selectinload(Book.shelf)], **given)",
        "session.scalar(select(Book).options(joinedload('*'), joinedload(Book.other)))",
        "session.scalar(select(Book).options(joinedload(Book.other), joinedload('*')))",
        "session.get(Book, 1, options=(joinedload(Book.labels), joinedload(Book.shelf)))",
        "session.scalar(select(Book).options(joinedload(Book.shelf)))",
        "session.scalar(select(Book).options(selectinload(Book.labels)).options(subqueryload(Book.shelf)).where(1))",
        "session.scalar(select(Book).join(Book.shelf).options(contains_eager(Book.shelf)))",
        "session.scalar(select(Book).options(immediateload(Book.shelf)))",
        "session.scalar(select(Book).options(sqlalchemy.orm.raiseload(Book.shelf)))",
        "session.scalar(select(Book).options(Load(Book).selectinload(Book.shelf)))",
        "session.scalar(select(Book).options(selectinload(Book.shelf.and_(Shelf.id > 1))))",
        "session.scalar(select(Book).options(selectinload(Book.shelf).options(joinedload(Shelf.books))))",
        "session.scalar(select(Book).options(selectinload(Book.shelf).selectinload(Shelf.books)))",
        "session.scalar(select(Book).options(*[selectinload(Book.shelf)]))",
        "session.scalar(select(Book).options(joinedload('*')))",
        "session.execute(select(Book).options(joinedload(Book.shelf))).unique().scalars().all()[0]",
        "session.scalar(select(Novel))",
        # Written on a base or a subclass, which the object may be of.
        "session.scalar(select(Tale).options(joinedload(Book.shelf)))",
        "session.scalar(select(Book).options(selectinload(Novel.shelf)))",
        "loaded.get(entity_id=1, context=ctx)",
        "loaded.get_multi(context=ctx)[1][0]",
        "books.get_with_shelf(context=ctx)[0]",
        # Not loaded here, or no object of the project.
        "given",
        "Book()",
        "session.scalar(select(Book.shelf_id))",
        "session.scalar(select(sqlalchemy.func.max(Book.id)))",
        "session.scalar(select(Label))",
        "made(session.get(Book, 1))",
        "books.helper(context=ctx)",
        "given.get(entity_id=1, context=ctx)",
        "ctx.get(entity_id=1, context=ctx)",
        # To delete an object, SQLAlchemy loads its collections.
        "books.delete(entity_id=1, context=ctx)",
    ],
)
def test_relationship_that_is_loaded(tmp_path: Path, loaded: str) -> None:
    """Every form of a loader option counts, and what is not loaded here is not reported."""
    check_body(tmp_path, f"book = {loaded}\nreturn book.shelf")


@pytest.mark.parametrize(
    "body",
    [
        "book: Tale = session.get(Book, 1)\nreturn book.shelf  # CV045",
        # Statements, options and objects under names.
        "stmt = select(Book)\nstmt = stmt.where(1)\nreturn session.scalar(stmt).shelf  # CV045",
        "stmt = select(Book)\nstmt = stmt.options(selectinload(Book.shelf))\nreturn session.scalar(stmt).shelf",
        "found = session.scalars(select(Book))\nfound = found.all()\nreturn found[0].shelf  # CV045",
        "opts = [selectinload(Book.shelf)]\nreturn session.get(Book, 1, options=opts).shelf",
        "book = session.get(Book, 1)\nother = book\nreturn other.shelf  # CV045",
        "book = session.get(Book, 1)\nbook = given\nreturn book.shelf",
        "if (book := session.get(Book, 1)) is not None:\n    return book.shelf  # CV045",
        # Iteration.
        "for book in session.scalars(select(Book)):\n    made(book.shelf)  # CV045",
        "for row in session.execute(select(Book, Label)):\n    made(row[0].shelf, row.Label.text)  # CV045",
        "for book, label in session.execute(select(Book, Label)):\n    made(book.shelf, label.text)  # CV045",
        "count, found = books.get_multi(context=ctx)\nreturn [book.shelf for book in found]  # CV045",
        "found = session.scalars(select(Book)).all()\nreturn {b.id: b.shelf for b in found if b.shelf}  # CV045",
        "found = session.scalars(select(Book)).all()\nreturn any(b.shelf for b in found)  # CV045",
        "for i, book in enumerate(session.scalars(select(Book))):\n    made(book.shelf)  # CV045",
        "found = [b for b in session.scalars(select(Book)) if b.id]\nreturn found[0].shelf  # CV045",
        "return sorted(session.scalars(select(Book)), key=lambda b: b.shelf.name)  # CV045",
        "return list(map(made, session.scalars(select(Book))))[0].shelf",
        "found = session.scalars(select(Book)).all()\nreturn [b.shelf for b in given]",
        "found = session.scalars(select(Book)).all()\nfound.sort(key=lambda b: b.shelf.name)  # CV045",
        "book = session.get(Book, 1)\nreturn f'{book.title} on {book.shelf!r}'  # CV045",
        "book = session.get(Book, 1)\nyield book\nmade(book.shelf)  # CV045",
        (
            "found = session.get(Book, 1)\nfor i in given:\n    for j in given:\n        for k in given:\n"
            "            found = (found, found)\nreturn found"
        ),
        (
            "book = session.get(Book, 1)\nfound = made()\nfor i in given:\n    while flag:\n"
            "        found = (found, [found, book])\nreturn found[1][1].shelf  # CV045"
        ),
        # Each access, and those of the objects that a relationship gives.
        "book = session.get(Book, 1)\nif book.shelf:  # CV045\n    return book.shelf.name",
        "return session.get(Book, 1).shelf.label  # CV045 CV045",
        "return session.get(Book, 1, options=[selectinload(Book.shelf)]).shelf.label  # CV045",
        "return session.get(Book, 1, options=[selectinload(Book.shelf).joinedload(Shelf.label)]).shelf.label",
        "return session.get(Book, 1, options=[selectinload(Book.shelf).options(joinedload(Shelf.label))]).shelf.label",
        "return session.get(Book, 1).other.label  # CV045 CV045",
        (
            "shelf = session.get(Shelf, 1, options=[selectinload(Shelf.books)])\n"
            "return [book.shelf for book in shelf.books]  # CV045"
        ),
        (
            "shelf = session.get(Shelf, 1, options=[selectinload(Shelf.books).selectinload(Book.shelf)])\n"
            "return [book.shelf for book in shelf.books]"
        ),
        # What leads back to an object that the session has sends no query, and leads to what was loaded with it.
        "return [part.volume for part in session.get(Volume, 1, options=[selectinload(Volume.parts)]).parts]",
        "return [part.volume.parts for part in session.get(Volume, 1).parts]  # CV045",
        "return [part.volume.label for part in session.get(Volume, 1).parts]  # CV045 CV045",
        # Between two that give one object each, only the side that has the key finds the other in the session.
        "return session.get(Card, 1, options=[selectinload(Card.case)]).case.card  # CV045",
        "return session.get(Case, 1, options=[selectinload(Case.card)]).card.case",
        "return session.get(Case, 1, options=[selectinload(Case.card)]).card.case.label  # CV045",
        # Up to four relationships in a row.
        f"return session.get(Node, 1).left.left.left.left.left.left.left  # {' '.join(['CV045'] * 5)}",
        # A write is no read, and what is written is there.
        "book = session.get(Book, 1)\nbook.shelf = given\nreturn book.shelf",
        "book = session.get(Book, 1)\nbook.shelf, given.x = given, 1",
        "shelf = session.get(Shelf, 1)\nshelf.books += [given]  # CV045",
        "shelf = session.get(Shelf, 1)\nshelf.books.append(given)  # CV045",
        "book = session.get(Book, 1)\ndel book.shelf",
        # Loaded afterwards, or read where that is right.
        "book = session.get(Book, 1)\nsession.refresh(book, ['shelf'])\nreturn book.shelf",
        "book = session.get(Book, 1)\nsession.refresh(book, attribute_names=['labels'])\nreturn book.shelf  # CV045",
        "book = session.get(Book, 1)\nsession.refresh(book)\nreturn book.shelf  # CV045",
        "book = session.get(Book, 1)\nbook.shelf = given\nsession.refresh(book)\nreturn book.shelf  # CV045",
        (
            "book = session.get(Book, 1)\nsession.refresh(book, ['shelf'])\nsession.refresh(book)\n"
            "return book.shelf  # CV045"
        ),
        "book = session.get(Book, 1, options=[selectinload(Book.shelf)])\nsession.refresh(book)\nreturn book.shelf",
        "book = session.get(Book, 1)\nsession.refresh(book, given)\nreturn book.shelf  # CV038",
        "book = session.get(Book, 1)\nsession.run_sync(lambda _: book.shelf)",
        "book = session.get(Book, 1)\ngiven.run_sync(lambda _: book.shelf)",
        "book = session.get(Book, 1)\nreturn made(lambda: book.shelf)  # CV045",
        "book = session.get(Book, 1)\ngiven.best = book\nreturn book.shelf  # CV045",
        "book = session.get(Book, 1)\nreturn book.awaitable_attrs.shelf",
        "return Book.shelf, select(Book.shelf)",
        # Options of one of two classes, and what leads back to several objects.
        (
            "row = session.execute(select(Shelf, Volume).options(selectinload(Shelf.label))).one()\n"
            "return row[0].label, row[1].label  # CV045"
        ),
        "return [tag.volumes for tag in session.get(Volume, 1, options=[selectinload(Volume.tags)]).tags]  # CV045",
        (
            "opts = (selectinload(Volume.label).selectinload(Label.book), selectinload(Shelf.label))\n"
            "row = session.execute(select(Shelf, Volume).options(*opts)).one()\n"
            "return row[1].label.book, row[0].label.book  # CV038"
        ),
        # Collections that are queries.
        "shelf = session.get(Shelf, 1)\nreturn shelf.log.all()  # CV045",
        "shelf = session.get(Shelf, 1)\nshelf.log.append(given)",
        "shelf = session.get(Shelf, 1)\nshelf.archive.add(given)\nreturn session.scalars(shelf.archive.select())",
        # Paths through the function.
        "if flag:\n    book = session.get(Book, 1)\nelse:\n    book = given\nreturn book.shelf  # CV045",
        (
            "if flag:\n    stmt = select(Book)\nelse:\n    stmt = select(Book).options(selectinload(Book.shelf))\n"
            "return session.scalar(stmt).shelf  # CV038"
        ),
        (
            "stmt = select(Book)\nif flag:\n    stmt = stmt.options(joinedload('*'))\n"
            "return session.scalar(stmt).shelf  # CV038"
        ),
        *(
            (
                f"stmt = select(Book){one}\nif flag:\n    stmt = select(Book){two}\n"
                f"return session.scalar(stmt).shelf  # {code}"
            )
            for one, two, code in (
                (".options(joinedload('*'))", "", "CV038"),
                (".options(joinedload(Book.shelf))", "", "CV038"),
                ("", ".options(joinedload(Book.shelf))", "CV038"),
                (".options(*given)", "", "CV045"),
                ("", ".options(*given)", "CV045"),
            )
        ),
        "book = session.get(Book, 1)\nif flag:\n    session.refresh(book, ['shelf'])\nreturn book.shelf  # CV038",
        ("book = session.get(Book, 1)\nif flag:\n    book = given\n    return book.shelf\nreturn book.shelf  # CV045"),
        "book = None\nwhile flag:\n    if book:\n        made(book.shelf)  # CV045\n    book = session.get(Book, 1)",
        (
            "book = None\nfor i in given:\n    if i:\n        continue\n    book = session.get(Book, i)\n"
            "    break\nreturn book.shelf  # CV045"
        ),
        (
            "book = given\nfor i in given:\n    if i:\n        book = session.get(Book, i)\n        continue\n"
            "    book = given\n"
            "return book.shelf  # CV045"
        ),
        (
            "opts = [selectinload(Book.shelf)] if flag else (joinedload(Book.shelf), joinedload(Book.other))\n"
            "book = session.get(Book, 1, options=opts)\nreturn book.shelf, book.other  # CV038"
        ),
        "try:\n    book = session.get(Book, 1)\nexcept ValueError:\n    book = given\nreturn book.shelf  # CV045",
        (
            "try:\n    book = session.get(Book, 1)\n    made()\nexcept ValueError:\n    return book.shelf  # CV045\n"
            "finally:\n    made(book.shelf)  # CV045"
        ),
        "book = session.get(Book, 1)\nif flag:\n    return\nelif given:\n    made(book.shelf)  # CV045\nmade()",
        "book = session.get(Book, 1)\nfor i in given:\n    return i\nreturn book.shelf  # CV045",
        "book = session.get(Book, 1)\nfor i in given:\n    made(i)\nelse:\n    return book.shelf  # CV045",
        # What ``break`` leaves is not there when the loop goes on, and what ``continue`` does is.
        *(
            (
                "book = session.get(Book, 1)\nfor i in given:\n"
                f"    made(book.title){code}\n    if i:\n        session.expire(book)\n        {leave}\n    made()"
            )
            for leave, code in (("break", ""), ("continue", "  # CV037"))
        ),
        *(
            f"book = session.get(Book, 1)\nmatch given:\n    case {pattern}:\n        return book.shelf"
            for pattern in ("[book]", "[1, *book]", "{'one': 1, **book}")
        ),
        "book = session.get(Book, 1)\nmatch given:\n    case 1 if book.shelf:  # CV045\n        made()",
        "book = session.get(Book, 1)\ntry:\n    made()\nexcept ValueError as book:\n    return book.shelf",
        (
            "book = session.get(Book, 1)\ntry:\n    made()\nexcept ValueError:\n    raise\nelse:\n"
            "    return book.shelf  # CV045"
        ),
        # Any statement of a ``try`` may be the last one before the handlers and ``finally``.
        *(
            f"book = session.get(Book, 1)\ntry:\n    made(1)\n    session.refresh(book, ['shelf'])\n{after}"
            for after in (
                "except ValueError:\n    made(book.shelf)  # CV038",
                "finally:\n    made(book.shelf)  # CV038",
                "except ValueError:\n    raise\nreturn book.shelf",
            )
        ),
        "with made() as book:\n    book = session.get(Book, 1)\nreturn book.shelf  # CV045",
        "book = session.get(Book, 1)\nwith made():\n    return book.shelf  # CV045",
        *(
            (
                "book = session.get(Book, 1)\nmatch given:\n    case 1:\n        session.refresh(book, ['shelf'])\n"
                f"    case {last}:\n        session.refresh(book, ['shelf'])\nreturn book.shelf  # CV038"
            )
            for last in ("_", "2")
        ),
        (
            "match given:\n    case 1:\n        book = session.get(Book, 1)\n    case _:\n        return None\n"
            "return book.shelf  # CV045"
        ),
        "book = session.get(Book, 1)\ndef inner():\n    return book.shelf\nreturn inner",
        "book = session.get(Book, 1)\nreturn lambda: book.shelf  # CV045",
        "book = session.get(Book, 1)\nreturn lambda book: book.shelf",
        "book = session.get(Book, 1)\nreturn [book.shelf for book in given]",
    ],
)
def test_paths_of_an_object(tmp_path: Path, body: str) -> None:
    """The object is followed through names, iteration, branches and relationships."""
    check_body(tmp_path, body)


BOOK = "book = session.get(Book, 1)\n"
SHELF = "shelf = session.get(Shelf, 1)\n"


@pytest.mark.parametrize(
    "body",
    [
        f"{BOOK}made(book.shelf)  # CV045\nother = book\nreturn other.shelf, book.shelf",
        f"{BOOK}made(book.other)  # CV045\nreturn book.shelf  # CV045",
        f"{BOOK}if flag:\n    made(book.shelf)  # CV045\nelse:\n    made(book.shelf)  # CV045\nreturn book.shelf",
        f"{BOOK}if flag:\n    made(book.shelf)  # CV045\nreturn book.shelf  # CV045",
        f"{BOOK}for i in given:\n    made(book.shelf)  # CV045\nreturn book.shelf  # CV045",
        # Objects of their own, though one line loads both.
        "one, two = session.get(Book, 1), session.get(Book, 2)\nreturn one.shelf, two.shelf  # CV045 CV045",
        "return session.get(Book, 1).shelf or session.get(Book, 1).shelf  # CV045 CV045",
        "for i in given:\n    book = session.get(Book, i)\n    made(book.shelf)  # CV045\n    made(book.shelf)",
        # A read of one of two objects is no read of the other one.
        (
            "one, two = session.get(Book, 1), session.get(Book, 2)\nmade((one if flag else two).shelf)  # CV045\n"
            "return two.shelf  # CV045"
        ),
        (
            "one, two = session.get(Book, 1), session.get(Book, 2)\nbook = one if flag else two\n"
            "return book.shelf, book.shelf  # CV045"
        ),
        (
            "one, two = session.get(Book, 1), session.get(Book, 2)\nmade(one.shelf, two.shelf)  # CV045 CV045\n"
            "return (one if flag else two).shelf"
        ),
        # Where a loop does not run, its items are not there.
        (
            "found = session.scalars(select(Book)).all()\nfor book in found:\n    made(book.shelf)  # CV045\n"
            "return [book.shelf for book in found], found[0].shelf"
        ),
        (
            "found = session.scalars(select(Book)).all()\nmade(sorted(found, key=lambda b: b.shelf.name))  # CV045\n"
            "for book in found:\n    made(book.shelf)"
        ),
        (
            "found = session.scalars(select(Book)).all()\nfor book in found:\n    if flag:\n"
            "        made(book.shelf)  # CV045\nreturn found[0].shelf  # CV045"
        ),
        (
            "found = session.scalars(select(Book)).all()\nfor book in found:\n    if flag:\n        break\n"
            "    made(book.shelf)  # CV045\nreturn found[0].shelf  # CV045"
        ),
        # What removes the value again needs another load.
        f"{BOOK}made(book.shelf)  # CV045\nsession.refresh(book)\nreturn book.shelf  # CV045",
        f"{BOOK}session.expire(book)\nmade(book.title)  # CV037\nreturn book.title",
        (
            f"{BOOK}session.expire(book)\nmade(book.title)  # CV037\nsession.expire(book, ['title'])\n"
            "return book.title  # CV037"
        ),
        (
            f"{BOOK}book.title = 'x'\nsession.flush()\nmade(book.size)  # CV037\nbook.title = 'y'\n"
            "session.flush()\nreturn book.size, book.size  # CV037"
        ),
        "session.expire(given)\nmade(given.name)  # CV037\nmade(given.name)\ngiven = made()\nreturn given.name",
        (
            "found = session.scalars(select(Book)).all()\nsession.expire_all()\n"
            "made([b.title for b in found])  # CV037\nreturn found[0].title"
        ),
        "session.expire(given)\nmade(given.name)  # CV037\nsession.expire(given)\nreturn given.name  # CV037",
        "x = given\nsession.expire(x)\nmade(x.name)  # CV037\nx = made()\nreturn x.name",
        (
            "session.expire(given.book)\nmade(given.book.title, given.book.title)  # CV037\ngiven = made()\n"
            "return given.book.title"
        ),
        (
            f"{BOOK}session.expire(book)\nmade(book.title, book.visits)  # CV037 CV037\n"
            "session.expire(book, ['title'])\nreturn book.title, book.visits  # CV037"
        ),
        # An expiration is the reason why a relationship is not there.
        f"{BOOK}session.expire(book)\nmade(book.shelf)  # CV037\nreturn book.shelf",
        f"{BOOK}if flag:\n    session.expire(book)\nreturn book.shelf  # CV037",
        f"{BOOK}session.expire(book, ['title'])\nreturn book.shelf  # CV045",
    ],
)
def test_one_entry_for_each_missing_load(tmp_path: Path, body: str) -> None:
    """What an object lacks is reported once, at the first read on each path, with the call that explains it best."""
    check_body(tmp_path, body)


REFRESH = "session.refresh(book, ['shelf'])"


@pytest.mark.parametrize(
    "body",
    [
        # What a part that may not run loads or reads.
        f"{BOOK}{REFRESH} if flag else None\nreturn book.shelf  # CV038",
        f"{BOOK}None if flag else {REFRESH}\nreturn book.shelf  # CV038",
        f"{BOOK}flag and {REFRESH}\nreturn book.shelf  # CV038",
        f"{BOOK}flag or {REFRESH}\nreturn book.shelf  # CV038",
        f"{BOOK}{REFRESH} or flag\nreturn book.shelf",
        f"{BOOK}{REFRESH} if {REFRESH} else flag\nreturn book.shelf",
        f"{BOOK}made(flag and book.shelf)  # CV045\nreturn book.shelf  # CV045",
        f"{BOOK}made(book.shelf and flag)  # CV045\nreturn book.shelf",
        f"{BOOK}made(book.shelf if flag else book.shelf)  # CV045 CV045\nreturn book.shelf",
        f"{BOOK}made(flag and (book := given))\nreturn book.shelf  # CV045",
        f"{BOOK}made((book := given) and flag)\nreturn book.shelf",
        f"{BOOK}made([i for i in given if book.shelf])  # CV045\nreturn book.shelf  # CV045",
        f"{BOOK}made(lambda: book.shelf)  # CV045\nreturn book.shelf  # CV045",
        # What a condition has read is read where it was true or false.
        f"{BOOK}if flag and book.shelf:  # CV045\n    return book.shelf",
        f"{BOOK}if flag and book.shelf:  # CV045\n    return None\nreturn book.shelf  # CV045",
        f"{BOOK}if flag or book.shelf:  # CV045\n    return book.shelf  # CV045\nreturn book.shelf",
        f"{BOOK}if not (flag and book.shelf):  # CV045\n    return book.shelf  # CV045\nreturn book.shelf",
        f"{BOOK}return book.shelf.name if flag and book.shelf else None  # CV045",
        f"{BOOK}while flag and book.shelf:  # CV045\n    made(book.shelf)",
        f"{BOOK}while book.shelf:  # CV045\n    made(book.shelf)\nreturn book.shelf",
        # The items of a comprehension: each comes to the first condition, and not to what follows.
        (
            "found = session.scalars(select(Book)).all()\nmade([b.title for b in found if b.shelf])  # CV045\n"
            "return [b.shelf for b in found]"
        ),
        (
            "found = session.scalars(select(Book)).all()\nmade([b.shelf for b in found if b.title])  # CV045\n"
            "return [b.shelf for b in found]  # CV045"
        ),
        *(
            (
                f"found = session.scalars(select(Book)).all()\nmade([b for b in found if {condition}])  # CV045\n"
                "return [b.shelf for b in found]  # CV045"
            )
            for condition in ("flag if b.shelf", "flag and b.shelf", "flag or b.shelf")
        ),
        (
            "found = session.scalars(select(Book)).all()\n"
            "return [b.shelf.name for b in found if b.title and b.shelf]  # CV045"
        ),
        f"{SHELF}return [b.title for b in shelf.books], shelf.books  # CV045",
    ],
)
def test_expressions_that_do_not_always_run(tmp_path: Path, body: str) -> None:
    """What stands behind a condition of an expression counts on the path where it runs, and there alone."""
    check_body(tmp_path, body)


FOUND = "found = session.scalars(select(Book)).all()\n"


@pytest.mark.parametrize(
    "body",
    [
        # The items are there before the loop runs, and what expires all objects expires those that follow too.
        f"{FOUND}for book in found:\n    made(book.title)  # CV037\n    session.expire_all()",
        "for book in session.scalars(select(Book)):\n    made(book.title)  # CV037\n    session.expire_all()",
        f"{FOUND}for i, book in enumerate(found):\n    made(book.title)  # CV037\n    session.expire_all()",
        f"{FOUND}for book in found:\n    made(book.title)\n    session.expire(book)",
        f"{FOUND}for book in found:\n    made(book.title)\n    session.expire_all()\n    break",
        (f"{FOUND}for book in found:\n    session.refresh(book)\n    made(book.title)\n    session.expire_all()"),
        # What a loop loads of each item is there in the list.
        f"{FOUND}for book in found:\n    {REFRESH}\nreturn [b.shelf for b in found], found[0].other  # CV045",
        f"{FOUND}for i, book in enumerate(found):\n    {REFRESH}\nreturn found[0].shelf",
        f"{FOUND}for book in found:\n    if flag:\n        {REFRESH}\nreturn found[0].shelf  # CV038",
        f"{FOUND}for book in found:\n    {REFRESH}\n    if flag:\n        break\nreturn found[0].shelf  # CV038",
        f"{FOUND}for book in found:\n    if flag:\n        continue\n    {REFRESH}\nreturn found[0].shelf  # CV038",
        f"{FOUND}for book in found:\n    made(book.shelf)  # CV045\n    {REFRESH}",
        f"{FOUND}for book in found:\n    book = given\n    {REFRESH}\nreturn found[0].shelf  # CV045",
        # What it loads of the object that another one leads to.
        (
            "book = session.get(Book, 1, options=[joinedload(Book.shelf)])\nsession.refresh(book.shelf, ['label'])\n"
            "return book.shelf.label"
        ),
        (
            f"{FOUND}for book in found:\n    {REFRESH}\n    session.refresh(book.shelf, ['label'])\n"
            "return found[0].shelf.label"
        ),
        f"{FOUND}for book in found:\n    return book.title\nreturn found[0].shelf  # CV045",
        # A loop over a part of a list says nothing of the others.
        *(
            f"{FOUND}for {target} in {part}:\n    {REFRESH}\nreturn [b.shelf for b in found]  # CV038"
            for target, part in (
                ("book", "[b for b in found if b.visits]"),
                ("book", "found[:1]"),
                ("i, book", "enumerate(found[1:])"),
            )
        ),
        *(
            f"{FOUND}two = {part}\nfor book in two:\n    {REFRESH}\nmade([b.shelf for b in two])\n"
            "return [b.shelf for b in found]  # CV038"
            for part in ("found[:1]", "[b for b in found if b.visits]")
        ),
        (
            "found = session.scalars(select(Shelf).options(selectinload(Shelf.books))).all()\nfor shelf in found:\n"
            "    for book in shelf.books[:1]:\n        session.refresh(book, ['other'])\n"
            "return [b.other for shelf in found for b in shelf.books]  # CV038"
        ),
        f"{FOUND}two = [b for b in found]\nfor book in two:\n    {REFRESH}\nreturn [b.shelf for b in found]",
        # Lists that are filled, or assigned together, may each have a part of them.
        *(
            f"{FOUND}{parts}for book in one:\n    {REFRESH}\nmade([b.shelf for b in one])\n"
            f"return [b.shelf for b in {others}]  # CV038"
            for parts, others in (
                (
                    (
                        "one, two = [], []\nfor b in found:\n    if b.visits:\n        one.append(b)\n"
                        "    else:\n        two.append(b)\n"
                    ),
                    "two",
                ),
                ("one = []\nfor b in found:\n    if b.visits:\n        one.append(b)\n", "found"),
                ("one = set()\nfor b in found:\n    if b.visits:\n        one.add(b)\n", "found"),
                ("one: list[Book] = list()\nif flag:\n    one.extend(found)\n", "found"),
                ("one, two = [b for b in found if b.visits], [b for b in found if not b.visits]\n", "two"),
                ("two, one = found[0], found[1:]\n", "[two]"),
                # Also when all of them are put into it.
                ("one = []\nfor b in found:\n    one.append(b)\n", "found"),
            )
        ),
        f"{FOUND}one, two = found, given\nfor book in one:\n    {REFRESH}\nreturn [b.shelf for b in found]",
        f"{FOUND}for book in found:\n    made(book.title)\nelse:\n    return found[0].shelf  # CV045",
        # Another name may stand for the object, or for another one of the same list.
        f"{BOOK}other = book\n{REFRESH}\nreturn other.shelf  # CV038",
        f"{BOOK}other = book\nsession.expire(book, ['shelf'])\nreturn other.shelf  # CV045",
        f"{BOOK}other = session.get(Book, 2)\n{REFRESH}\nreturn other.shelf  # CV045",
        f"{BOOK}{FOUND}for other in found:\n    session.refresh(other, ['shelf'])\nreturn book.shelf  # CV045",
        f"{FOUND}book = found[0]\n{REFRESH}\nreturn found[1].shelf  # CV038",
        f"{FOUND}session.refresh(found[0], ['shelf'])\nreturn found[0].shelf  # CV038",
        # A list that is filled.
        "found = []\nfound.append(session.get(Book, 1))\nreturn found[0].shelf  # CV045",
        (
            "found = []\nfor i in given:\n    found.append(session.get(Book, i))\n"
            "return [b.shelf for b in found]  # CV045"
        ),
        (
            f"found = []\nfor i in given:\n    book = session.get(Book, i)\n    {REFRESH}\n    found.append(book)\n"
            "return [b.shelf for b in found]"
        ),
        "found = set()\nfound.add(session.get(Book, 1))\nreturn [b.shelf for b in found]  # CV045",
        "found = []\nfound.extend(session.scalars(select(Book)))\nreturn found[0].shelf  # CV045",
        "found = []\nfound.insert(0, session.get(Book, 1))\nreturn found[0].shelf  # CV045",
        "given.append(session.get(Book, 1))\nreturn given[0].shelf",
        f"{BOOK}found = []\nfound.append(given)\nreturn found[0].shelf, book.shelf  # CV045",
        "opts = []\nopts.append(selectinload(Book.shelf))\nreturn session.get(Book, 1, options=opts).shelf",
        "opts = []\nopts.append(joinedload(Book.other))\nreturn session.get(Book, 1, options=opts).shelf  # CV045",
        "opts = []\nopts.append(given)\nreturn session.get(Book, 1, options=opts).shelf  # CV038",
        (
            "opts = [joinedload(Book.other)]\nopts.append(given)\n"
            "return session.get(Book, 1, options=opts).shelf  # CV038"
        ),
        (
            "opts = [joinedload(Book.other)]\nopts.count(given)\n"
            "return session.get(Book, 1, options=opts).shelf  # CV045"
        ),
        (
            "opts = []\nif flag:\n    opts.append(joinedload(Book.other))\nopts.append(joinedload(Book.shelf))\n"
            "book = session.get(Book, 1, options=opts)\nreturn book.shelf, book.other  # CV038"
        ),
    ],
)
def test_items_of_a_list(tmp_path: Path, body: str) -> None:
    """An item has what became of it in a loop, and a list what was put into it."""
    check_body(tmp_path, body)


@pytest.mark.parametrize(
    "body",
    [
        f"{SHELF}shelf.books = [given]  # CV045\nreturn shelf.books",
        f"{SHELF}shelf.books = given  # CV045",
        f"{SHELF}shelf.log = [given]  # CV045",
        f"{SHELF}made(shelf.books)  # CV045\nshelf.books = []",
        "session.scalars(select(Shelf)).all()[0].books = []  # CV045",
        "shelf = session.get(Shelf, 1, options=[selectinload(Shelf.books)])\nshelf.books = []",
        f"{SHELF}session.expire(shelf)\nshelf.name = 'x'\nshelf.books = []  # CV037",
        "shelf = Shelf()\nshelf.books = []\nsession.add(shelf)\nsession.flush()\nshelf.books = []",
        "shelf = Shelf()\nsession.add(shelf)\nsession.flush()\nshelf.books = []  # CV045",
        f"{BOOK}session.expire(book)\nbook.visits = [1]",
        # One object, also where only the value tells.
        f"{SHELF}shelf.label = given\nshelf.label = None",
        f"{BOOK}book.other = given",
        f"{BOOK}book.other = [given]  # CV045",
        "found = session.scalar(stmt)\nfound.shelf = given\nfound.books = [i for i in given]  # CV038",
        f"{SHELF}del shelf.books",
    ],
)
def test_assignment_to_a_collection(tmp_path: Path, body: str) -> None:
    """To replace the collection of an object, SQLAlchemy loads the old one."""
    check_body(tmp_path, body)


OUT = "class Out(BaseModel):\n    title: str\n"
WHOLE = "Out.model_validate(book)"


@pytest.mark.parametrize(
    "body",
    [
        f"{BOOK}session.expire(book)\nreturn {WHOLE}  # CV037",
        f"{BOOK}session.expire_all()\nreturn Out.model_validate(book, from_attributes=True)  # CV037",
        f"{BOOK}session.expire_all()\nreturn Out.model_validate(obj=book)  # CV037",
        f"{FOUND}session.expire_all()\nreturn [{WHOLE} for book in found]  # CV037",
        "session.expire(given)\nreturn Out.model_validate(given)  # CV037",
        f"{BOOK}if flag:\n    session.expire(book)\nreturn {WHOLE}  # CV037",
        # Each time that somebody has to load it, and not again for what is loaded with that.
        f"{BOOK}session.expire(book)\nmade({WHOLE})  # CV037\nreturn {WHOLE}, book.title",
        f"{BOOK}session.expire(book)\nmade({WHOLE})  # CV037\nsession.expire(book)\nreturn book.title  # CV037",
        # To load it as a whole leaves out the relationships that load lazily.
        f"{BOOK}session.expire(book)\nmade({WHOLE})  # CV037\nmade(book.labels)\nreturn book.shelf  # CV037",
        f"{BOOK}session.expire(book)\nmade({WHOLE})  # CV037\nsession.refresh(book, ['shelf'])\nreturn book.shelf",
        f"{BOOK}session.expire(book)\nmade(book.title)  # CV037\nreturn {WHOLE}  # CV037",
        f"{BOOK}session.expire(book)\nsession.refresh(book)\nreturn {WHOLE}",
        f"{BOOK}session.expire(book)\nbook = session.get(Book, 1)\nreturn {WHOLE}",
        f"{BOOK}session.expire(book)\nbook.title = 'x'\nsession.flush()\nreturn {WHOLE}",
        f"book = Book()\nsession.expire_all()\nreturn {WHOLE}",
        f"{BOOK}session.expire(book)\nreturn made(book), Out.model_validate(given), Out.model_construct(book)",
        # Nothing says that the class reads the attribute.
        f"{BOOK}session.expire(book, ['title'])\nreturn {WHOLE}",
        f"{BOOK}return {WHOLE}",
    ],
)
def test_an_expired_object_whose_attributes_a_schema_reads(tmp_path: Path, body: str) -> None:
    """``model_validate`` reads them one by one, as any other code would."""
    entries = check(tmp_path, f"{OBJECTS}{OUT}{ROUTE}{indent(body, '    ').strip()}\n", models=MODELS, crud=CRUD)
    for entry in entries:
        is_whole = "model_validate" in entry.message
        assert is_whole == ("` reads the attributes of `" in entry.message)
        assert "refresh(" in (entry.fix or "")
        assert not is_whole or '["' not in (entry.fix or "")


INSERT = "session.add(book)\nsession.flush()\n"


@pytest.mark.parametrize(
    "body",
    [
        # What a query would load with the object is not there either.
        f"book = Book(shelf_id=1)\n{INSERT}return book.shelf, book.labels  # CV045 CV045",
        f"book = Book(shelf_id=1)\n{INSERT}session.refresh(book)\nreturn book.shelf, book.labels  # CV045",
        # Without the key that leads to it, one object is None, which takes no query.
        f"book = Book(title='x')\n{INSERT}return book.shelf  # CV038",
        f"book = Book()\nbook.shelf_id = 1\n{INSERT}return book.shelf  # CV045",
        f"book = Book()\n{INSERT}session.refresh(book, ['labels'])\nreturn book.labels, book.other  # CV038",
        "book = Book()\nsession.add(book)\nmade(book.labels)\nsession.flush()\nreturn book.labels  # CV045",
        "book = Book()\nif flag:\n    session.add(book)\nsession.flush()\nreturn book.labels  # CV045",
        # Given before the flush.
        f"book = Book(shelf=given)\n{INSERT}return book.shelf",
        f"book = Book()\nbook.shelf = given\n{INSERT}return book.shelf",
        f"book = Book()\nbook.labels.append(given)\n{INSERT}return book.labels",
        f"book = Book()\nbook.labels += [given]\n{INSERT}return book.labels",
        f"book = Book(**given)\n{INSERT}return book.labels  # CV038",
        # The other side of a relationship may fill it.
        "part = Part(volume=volume)\nsession.add_all([volume, part])\nsession.flush()\nreturn volume.parts  # CV038",
        "volume.parts.append(part)\nsession.add(part)\nsession.flush()\nreturn part.volume  # CV038",
        "part.volume = volume\nsession.add(volume)\nsession.flush()\nreturn volume.parts  # CV038",
        "tag = Tag()\nvolume.tags.append(tag)\nsession.add(tag)\nsession.flush()\nreturn tag.volumes  # CV038",
        f"book = Book()\nfound = []\nfound.append(book)\n{INSERT}return book.labels  # CV045",
        # The same object under another name, and in a list.
        f"book = Book()\nfound = [book]\n{INSERT}return found[0].labels  # CV045",
        (
            "found = []\nfor i in given:\n    book = Book(title=i)\n    session.add(book)\n    found.append(book)\n"
            "session.flush()\nreturn [b.labels for b in found]  # CV045"
        ),
        "found = [Book()]\nsession.add_all(found)\nsession.flush()\nreturn found[0].labels  # CV045",
        f"book = Book()\nother = book\n{INSERT}return other.labels  # CV045",
        f"book = Book(labels=given)\nother = book\n{INSERT}return other.labels",
        f"book = Book()\nother = book\nbook.labels = given\n{INSERT}return other.labels  # CV038",
        f"book = Book()\nfound = [book]\nbook.labels.append(given)\n{INSERT}return found[0].labels  # CV038",
        f"book = Book()\nfound = [book]\nmade(Tag(books=[book]))\n{INSERT}return found[0].labels  # CV038",
        (
            "found = [Book()]\nmade(Tag(books=found))\nsession.add_all(found)\nsession.flush()\n"
            "return found[0].labels  # CV038"
        ),
        f"book = Book()\nfound = [book, Book()]\n{INSERT}return found[1].labels",
        # What is assigned after the flush.
        f"book = Book(shelf_id=1)\nfound = [book]\n{INSERT}book.shelf = given\nreturn found[0].shelf  # CV038",
        f"book = Book()\nother = book\n{INSERT}book.labels = given  # CV045\nreturn other.labels",
        f"book = Book(shelf_id=1)\nother = book\n{INSERT}other.shelf = given\nreturn book.shelf  # CV038",
        # One of two objects.
        "book = Book() if flag else session.get(Book, 1)\nsession.flush()\nreturn book.labels",
        (
            "book = session.get(Book, 1)\nif flag:\n    book = Book()\n    session.add_all((book,))\n"
            "session.flush()\nreturn book.labels  # CV038"
        ),
        f"book = Book(shelf=given)\nsession.expire_all()\n{INSERT}return book.shelf",
        "session.add_all({book, Book()})\nsession.flush()\nreturn book.labels",
        # Never written.
        "book = Book()\nsession.flush()\nreturn book.shelf",
        "book = Book()\nsession.add(book)\nreturn book.shelf",
    ],
)
def test_relationship_of_an_object_made_here(tmp_path: Path, body: str) -> None:
    """A flush writes an object and loads none of the relationships that it was not given."""
    first = "from app.models import Part, Tag\n"
    check_body(tmp_path, f"volume = Volume()\npart = Part()\n{body}" if "volume" in body else body, before=first)


HELPERS = (
    "from app.crud import BooksCRUD\n"
    "class Repository[T]:\n    def __init__(self, session: Session):\n        self._session = session\n"
    "    def add(self, entity: T) -> T:\n        self._session.add(entity)\n        self._session.flush()\n"
    "        return entity\n    def put(self, entity: T) -> T:\n        self._session.add(entity)\n"
    "        return entity\nclass Shop(Repository[Book]): ...\n"
    "def save(session: Session, book: Book) -> Book:\n    session.add(book)\n    session.flush()\n    return book\n"
    "def twice(session: Session, given):\n    given.title = 'x'\n    return save(session, given)\n"
    "def fresh(session: Session, book):\n    save(session, book)\n    session.refresh(book)\n    return book\n"
    "def whole(session: Session, book):\n    save(session, book)\n    session.refresh(book, ['labels'])\n"
    "    return book\n"
    "def reread(session: Session, book):\n    session.add(book)\n    session.flush()\n"
    "    return session.scalar(select(Book).where(Book.id == book.id).options(selectinload(Book.shelf)))\n"
    "def start(session: Session, title):\n    book = Book(title=title, shelf_id=1)\n    return save(session, book)\n"
    "def load(session: Session, book):\n    session.refresh(book, ['labels'])\n"
    "def found_or_made(session: Session, title):\n    if found := session.scalar(select(Book)):\n"
    "        return found, False\n    return save(session, Book(title=title)), True\n"
    "class Desk:\n    def __init__(self, session: Session):\n        self.shop = Shop(session)\n"
    "    def take(self, title):\n        return self.shop.add(Book(title=title))\n"
    "class Kept(BooksCRUD):\n    def keep(self, *, book, context: Context):\n"
    "        context.session.add(book)\n        context.session.flush()\n        return book\nkept = Kept()\n"
    "@router.get('/all')\ndef each(session: Session, given):\n    twice(session, given)\n"
    "    fresh(session, given)\n    whole(session, given)\n    reread(session, given)\n    start(session, 'x')\n"
    "    found_or_made(session, 'x')\n    Desk(session).take('x')\n    Shop(session).put(given)\n"
    "    kept.keep(book=given, context=Context(session=session, user=given))\n    load(session, given)\n"
)


@pytest.mark.parametrize(
    "body",
    [
        "book = save(session, Book(shelf_id=1))\nreturn book.shelf, book.labels, book.title  # CV045 CV045",
        "book = Shop(session).add(Book(shelf_id=1))\nreturn book.shelf  # CV045",
        "shop = Shop(session)\nreturn shop.add(Book()).labels  # CV045",
        "return twice(session, Book()).labels  # CV045",
        "book = Book()\nbook.shelf_id = 1\nreturn save(ctx.session, book).shelf  # CV045",
        "book = Book()\nsave(session, book)\nreturn book.labels  # CV045",
        "found = [save(session, Book(title=title)) for title in given]\nreturn [b.labels for b in found]  # CV045",
        "book = save(session, Book())\nreturn book.shelf  # CV038",
        "book = Shop(session).put(Book())\nsession.flush()\nreturn book.labels  # CV045",
        "book = kept.keep(book=Book(), context=ctx)\nreturn book.labels  # CV045",
        "return Desk(session).take('x').labels  # CV045",
        # Not each path gives such an object.
        "book, is_new = found_or_made(session, 'x')\nreturn book.labels  # CV038",
        # The function makes it itself.
        "book = start(session, 'x')\nreturn book.shelf, book.labels  # CV045 CV045",
        # A refresh loads what its mapping says.
        "book = fresh(session, Book(shelf_id=1))\nreturn book.labels, book.shelf  # CV045",
        # It has the relationship, or is loaded again.
        "book = save(session, Book(shelf=given, labels=[]))\nreturn book.shelf, book.labels",
        "book = save(session, Book())\nbook.shelf = given\nreturn book.shelf",
        "book = save(session, Book())\nsession.refresh(book, ['labels'])\nreturn book.labels",
        "return whole(session, Book()).labels",
        "book = Book()\nwhole(session, book)\nreturn book.labels",
        "book = Book()\nfresh(session, book)\nreturn book.labels",
        "return reread(session, Book()).shelf",
        f"book = save(session, Book())\n{BOOK}return book.labels",
        "book = save(session, Book())\nload(session, book)\nreturn book.labels",
        "book = Book()\nsession.add(book)\nsession.flush()\nload(session, book)\nreturn book.labels",
        # It is not flushed, or leaves the session, or was there before.
        "return Shop(session).put(Book()).labels",
        "book = save(session, Book())\nsession.rollback()\nreturn book.labels, book.title",
        "book = Book()\nbook.title = 'x'\nsave(session, book)\nsession.flush()\nreturn book.changed",
        "return save(session, given).labels",
        "return made(Book()).labels",
    ],
)
def test_relationship_of_an_object_that_a_function_gives_back(tmp_path: Path, body: str) -> None:
    """A function that adds a new object and flushes gives back one like that which the code would have made itself."""
    check_body(tmp_path, body, before=HELPERS)


def test_one_entry_for_what_the_function_reads_of_it_as_well(tmp_path: Path) -> None:
    """It asks to load the relationship there, and then the caller has it."""
    peek = "def peek(session: Session):\n    b = save(session, Book())\n    made(b.labels)  # CV045\n    return b\n"
    check_body(tmp_path, "return peek(session).labels", before=HELPERS + peek)


def test_message_on_an_object_that_a_function_gives_back(tmp_path: Path) -> None:
    """It is the one that the same code without the function has."""
    [entry] = check_body(tmp_path, "book = save(session, Book())\nreturn book.labels  # CV045", before=HELPERS)
    assert f"the object from line {entry.line - 1} does not have it" in entry.message
    assert entry.fix == 'load it before, by its name: `await session.refresh(book, ["labels"])`'


GIVES_NEW = (
    "def add(session: Session, given):\n    book = Book(title='x')\n    session.add(book)\n    session.flush()\n"
)
FILL = "def fill(book: Book, session: Session):\n    "
SHOP = "class Shop:\n    def __init__(self, session: Session):\n        self.session = session\n"
NEW = "new = {}\n    session.add(new)\n    session.flush()\n    fill(new, session)"


@pytest.mark.parametrize(
    ("gives", "gets"),
    [
        ("fill(book, session)", f"{FILL}book.labels.clear()  # CV045"),
        ("return fill(session=session, book=book)", f"{FILL}return [one.text for one in book.labels]  # CV045"),
        ("fill(book, session)", "def fill(one, session: Session):\n    made(one.labels, one.labels)  # CV045"),
        ("fill(book)", "async def fill(book):\n    book.labels = []  # CV045"),
        ("start(book, session)", f"def start(book, session):\n    fill(book, session)\n{FILL}book.labels  # CV045"),
        ("again(book, 1)", "def again(book: Book, n):\n    made(book.labels)  # CV045\n    again(book, n + 1)"),
        ("Shop(session).fill(book)", f"{SHOP}    def fill(self, book: Book):\n        return book.labels  # CV045"),
        ("Shop.fill(Shop(session), book)", f"{SHOP}    def fill(self, book):\n        return book.labels  # CV045"),
        ("Shop(book)", "class Shop:\n    def __init__(self, book):\n        self.size = len(book.labels)  # CV045"),
        (
            "Shop.Till(book)",
            "class Shop:\n    class Till:\n        def __init__(self, book):\n            book.labels  # CV045",
        ),
        # Another object that the same function makes.
        (NEW.format("Book(labels=[])") + "\n    " + NEW.format("Book()"), f"{FILL}book.labels  # CV045"),
        (NEW.format("Book()") + "\n    " + NEW.format("Book(labels=[])"), f"{FILL}book.labels  # CV045"),
        (NEW.format("Book(**given)") + "\n    " + NEW.format("Book()"), f"{FILL}book.labels  # CV045"),
        (NEW.format("Shelf()") + "\n    " + NEW.format("Book()"), f"{FILL}book.labels  # CV045"),
        (NEW.format("Book(labels=[])") + "\n    " + NEW.format("Book(labels=given)"), f"{FILL}book.labels"),
        (
            "start(book, session)\n    start(given, session)",
            f"def start(one, s: Session):\n    fill(one, s)\n{FILL}book.labels  # CV045",
        ),
        # In one place it lacks it, and in another one it has it.
        ("fill(session.get(Book, 1), session)\n    fill(book, session)", f"{FILL}book.labels  # CV045"),
        # Loaded in the meantime, by the one that gives it or the one that gets it, or given before.
        ("session.refresh(book)\n    fill(book, session)", f"{FILL}book.labels"),
        ("fill(book, session)", f"{FILL}session.refresh(book, ['labels'])\n    book.labels"),
        ("fill(book, session)", f"{FILL}book.title\n    book = session.get(Book, 1)\n    book.labels"),
        (NEW.format("Book(labels=[])"), f"{FILL}book.labels"),
        ("fill(Book(), session)", f"{FILL}book.labels"),
        # The entry of the first read speaks for the others.
        ("made(book.labels)  # CV045\n    fill(book, session)", f"{FILL}book.labels"),
        # It may be None, which takes no query, or have been filled from the other side.
        ("fill(book, session)", f"{FILL}book.shelf"),
        (NEW.format("Book()\n    made(Label(book=new))"), f"{FILL}book.labels"),
        # Another object, one that goes along with others, and what somebody else gets.
        ("fill(given, session)", f"{FILL}book.labels"),
        ("fill(*[book, session])", f"{FILL}book.labels"),
        ("made(book)", f"{FILL}book.labels"),
    ],
)
def test_an_object_that_is_new_to_the_session_and_given_on(tmp_path: Path, gives: str, gets: str) -> None:
    """No query has loaded anything with it, whatever the mapping says; the entry says who gives such a one."""
    source = f"{GIVES_NEW}    {gives}\n{gets}\n{GET}def route(session: Session):\n    add(session, made())\n"
    for entry in check(tmp_path, f"{OBJECTS}{source}", models=MODELS, crud=CRUD):
        is_told = "gives it an object that it has just made" in entry.message
        assert (entry.severity, "`app.m.add` gives" in entry.message) == ("review" if is_told else "edit", is_told)
        assert is_told != ("# CV045" in gives)
        name = "new" if "new = " in gives else "book"
        assert not is_told or entry.fix == (
            f'in `app.m.add`, after the flush, load it by its name: `await session.refresh({name}, ["labels"])`, '
            "or give the new object a value there, as `Book(labels=...)`"
        )


@pytest.mark.parametrize(
    ("name", "read", "load"),
    [
        ("book", "book.labels", '(book, ["labels"])'),
        ("one", "book.shelf.name", '(one, ["shelf"])'),
        ("one", "[item.labels for item in [book]]", '(..., ["labels"])'),
    ],
)
def test_who_loads_what_a_new_object_lacks(tmp_path: Path, name: str, read: str, load: str) -> None:
    """The function that made it may be the only one with a session, and has names of its own."""
    source = (
        f"def add(s: Session):\n    {name} = Book(shelf_id=1)\n    s.add({name})\n    s.flush()\n    fill({name})\n"
        f"def fill(book):\n    made({read})  # CV045\n{GET}def route(s: Session):\n    add(s)\n"
    )
    [entry] = check(tmp_path, f"{OBJECTS}{source}", models=MODELS, crud=CRUD)
    assert f"in `app.m.add`, after the flush, load it by its name: `await s.refresh{load}`, or" in (entry.fix or "")


def test_an_object_that_a_test_has_made_and_given_on(tmp_path: Path) -> None:
    """The application is right with what it loads itself, so only a helper of the tests has an entry."""
    tests = (
        "from app.models import Book\nfrom app.service import fill\n"
        "def size(book):\n    return len(book.labels)  # CV045\n"
        "def test_one(session: Session):\n    book = Book()\n    session.add(book)\n    session.flush()\n"
        "    fill(book, session)\n    assert size(book) == 0\n"
    )
    service = f"from app.models import Book\n{FILL}made(book.labels)\n    session.flush()\n"
    kept = f"from app.models import Book\n{GIVES_NEW}    size(book)\ndef size(book: Book):\n    return book.labels\n"
    check(tmp_path, LOAD, tests, models=MODELS, crud=CRUD, service=service, kept=kept)


def test_relationship_of_an_object_that_was_assigned(tmp_path: Path) -> None:
    """What the assigned object has itself is not known."""
    check_body(tmp_path, f"{BOOK}book.shelf = given\nreturn book.shelf.label  # CV038")


def test_many_conditional_assignments(tmp_path: Path) -> None:
    """What may be so on each of many paths does not grow with their number."""
    changes = "".join(f"if given.a{i}:\n    book.a{i} = given.a{i}\n" for i in range(60))
    check_body(
        tmp_path, f"{BOOK}{changes}if flag:\n    book.shelf = given\nreturn book.shelf, book.other  # CV038 CV045"
    )


MANY = 24
LIMIT = 4
"""How many seconds of CPU time the report may take for one of the functions below, which take less than one."""
TREE = "node = session.get(Node, 1)\n"


@pytest.mark.parametrize(
    "body",
    [
        # Each step along a relationship gives another object.
        (
            f"{TREE}for key in given:\n    while node.key != key:\n        if key < node.key:\n"
            "            node = node.left  # CV045\n        else:\n            node = node.right  # CV045"
        ),
        (
            f"{TREE}while flag:\n    while given:\n        if flag:\n            node = node.left  # CV045\n"
            "        elif given:\n            node = node.right  # CV045\n        else:\n"
            "            node = node.up  # CV045"
        ),
        "link = session.get(Link, 1)\nwhile flag:\n"
        + "".join(f"    if given == {i}:\n        link = link.to{i}  # CV045\n" for i in range(9)),
        # Each condition gives another statement, list of options or row.
        *(
            f"stmt, opts = select(Book), []\n{lines}return session.scalar(stmt.options(*opts)).shelf{code}"
            for code, lines in (
                (code, "".join(line.format(i) for i in range(MANY)))
                for line, code in (
                    ("if given.a{0}:\n    stmt = stmt.options(joinedload(Book.a{0}))\n", "  # CV045"),
                    ("if given.a{0}:\n    opts = [*opts, joinedload(Book.a{0})]\n", "  # CV038"),
                    ("if given.a{0}:\n    opts.append(joinedload(Book.a{0}))\n", "  # CV038"),
                    ("stmt = stmt.options(joinedload(Book.a{0})) if given.a{0} else stmt\n", "  # CV045"),
                    ("if given.a{0}:\n    stmt = stmt.add_columns(Shelf)\n", "  # CV045"),
                )
            )
        ),
        (
            "stmt = select(Book)\n"
            + "".join(
                f"if given.a{i}:\n    stmt = stmt.add_columns({('Shelf', 'Label')[i % 2]})\n" for i in range(MANY)
            )
            + "return session.scalar(stmt).shelf  # CV038"
        ),
    ],
)
def test_functions_with_many_paths(tmp_path: Path, body: str) -> None:
    """The time to read a function does not grow with the number of ways through it."""
    source = f"{OBJECTS}{ROUTE}{indent(body, '    ').strip()}\n"
    analysis = analysed(tmp_path, source, models=MODELS, crud=CRUD)
    before = time.process_time()
    entries = entries_of(analysis)
    assert time.process_time() - before < LIMIT
    assert [entry.code for entry in entries] == EXPECTED_CODE.findall(body)


@pytest.mark.parametrize(
    "body",
    [
        # Nothing says the class.
        "return session.get(given, 1).shelf  # CV038",
        "return session.scalar(stmt).shelf  # CV038",
        "return session.scalars(select(given)).one().shelf  # CV038",
        "return [b.shelf for b in session.scalars(stmt)]  # CV038",
        "book: Book = session.scalar(stmt)\nreturn book.shelf  # CV038",
        "found: list[Book] = session.scalars(stmt).all()\nreturn found[0].shelf or found[0].books  # CV038",
        "stmt = made(select(Book))\nreturn session.scalar(stmt).shelf  # CV038",
        "return session.scalar(select(Book).of_vendor(1)).shelf  # CV038",
        "return (session.scalar(stmt) or session.get(Book, 1)).shelf  # CV038",
        "return (session.get(given, 1) or session.get(Book, 1)).shelf  # CV038",
        "return session.get(given, 1).title",
        "return session.get(given, 1).shelf()",
        "return session.get(given, 1, options=[selectinload(given.shelf)]).shelf",
        "return session.scalar(text('x')).shelf",
        "return session.get(Label, 1).book  # CV038",
        # The class is known, and not what the options load.
        "return session.get(Book, 1, options=given).shelf  # CV038",
        "return session.get(Book, 1, options=[sqlalchemy.orm.of_vendor(Book.shelf)]).shelf  # CV038",
        "return session.get(Book, 1, options=[*given, joinedload(Book.other)]).shelf  # CV038",
        "return session.get(Book, 1, options=[joinedload(Book.other), *given]).shelf  # CV038",
        "return session.get(Book, 1, **given).shelf  # CV038",
        "return session.scalar(select(*given)).shelf  # CV038",
        "return session.execute(select(*given, Book)).one()[1].shelf",
        "return session.execute(select(Book).add_columns(*given, Shelf)).one()[1].label",
        "return session.get(Book, 1, options=[selectinload(made.shelf_of(Book))]).shelf  # CV038",
        "return session.scalar(select(Book).options(*given)).shelf  # CV038",
        "return session.scalar(select(Book).options(made(Book))).shelf  # CV038",
        "stmt = made(select(Book).options(selectinload(Book.shelf)))\nreturn session.scalar(stmt).shelf",
        "return plain.get(entity_id=1, context=ctx).shelf  # CV038",
        "return books.get_cached().shelf  # CV038",
    ],
)
def test_lazy_relationship_that_is_not_proven(tmp_path: Path, body: str) -> None:
    """Without the class, or with a statement or options that are not in sight, the entry is one to review."""
    check_body(tmp_path, body)


@pytest.mark.parametrize(
    "source",
    [
        # Statements and options of the module, and a function that is async already.
        f"BOOKS = select(Book)\n{ROUTE}return session.scalar(BOOKS).shelf  # CV045\n",
        f"OPTIONS = [*OPTIONS]\n{ROUTE}return session.get(Book, 1, options=OPTIONS).shelf  # CV038\n",
        f"OPTIONS = (selectinload(Book.shelf),)\n{ROUTE}return session.scalar(select(Book).options(*OPTIONS)).shelf\n",
        "async def go(session: Session):\n    book = await session.get(Book, 1)\n    return book.shelf  # CV045\n",
        (
            "async def go(session: Session):\n    async for book in await session.stream_scalars(select(Book)):\n"
            "        made(book.shelf)  # CV045\n"
        ),
        # Where the session stays sync, the relationship loads on access as before.
        f"{GET}def route():  # CV021\n    with Session(eng) as session:\n        return session.get(Book, 1).shelf\n",
        "def one(session: Session):  # CV021\n    return session.get(Book, 1).shelf\n",
        (
            "def read(session: Session):\n    return session.get(Book, 1).shelf\n"
            "async def go(session: Session):\n    return await session.run_sync(read)\n"
        ),
        (
            "def upgrade(connection: sqlalchemy.Connection, session: Session):\n    async def inner():\n"
            "        book = await session.get(Book, 1)\n        return book.shelf\n    return inner\n"
        ),
        # In a class of kwik or of the project that loads its own model.
        (
            "from kwik.crud import AutoCRUD, UserCtx\n"
            "class Books(AutoCRUD[UserCtx, Book, BaseModel, BaseModel, int]):\n"
            "    def name(self, context: UserCtx):\n        book = self.get(entity_id=1, context=context)\n"
            "        return book.shelf  # CV045\n    def get(self, *, entity_id, context):\n"
            "        book = super().get(entity_id=entity_id, context=context)\n        made(book.shelf)  # CV045\n"
            "        return book\n"
            "    def first(self, context: UserCtx):\n"
            "        return context.session.scalar(select(self.model)).shelf  # CV045\n"
            f"{ROUTE}Books().name(ctx)\n    Books().first(ctx)\n"
        ),
        (
            "from app import models\nclass Shop:\n    model = models.Book\n    options = (joinedload(Book.other),)\n"
            "    def find(self, session: Session):\n"
            "        found = session.get(self.model, 1, options=self.options)\n"
            "        return found.other, found.shelf  # CV045\n"
            f"{GET}def route(session: Session):\n    return Shop().find(session)\n"
        ),
        (
            "class Repo[M]:\n    model: type[M]\n    def find(self, session: Session):\n"
            f"        return session.get(self.model, 1).shelf  # CV038\n{GET}def route(session: Session):\n"
            "    return Repo().find(session)\n"
        ),
    ],
)
def test_where_lazy_relationships_are_reported(tmp_path: Path, source: str) -> None:
    """Only what an async session loads is reported, in any function that runs in the event loop."""
    check(tmp_path, OBJECTS + source, models=MODELS, crud=CRUD)


def test_object_of_a_crud_class_in_code_that_stays_sync(tmp_path: Path) -> None:
    """The analysis reports the call there; what its object lacks would be a second finding for it."""
    kept = "from app.crud import books\ndef main(ctx: Context):\n    return books.get(entity_id=1, context=ctx).shelf\n"
    check(tmp_path, "", kept=kept, models=MODELS, crud=CRUD)


def test_messages_on_a_lazy_relationship(tmp_path: Path) -> None:
    """The entry names the relationship, where the object was loaded and what loads the relationship with it."""
    source = (
        "book = session.get(Book, 1)\nmade(book.shelf)  # CV045\n"
        "made(session.scalar(stmt).shelf)  # CV038\nmade(books.get(entity_id=1, context=ctx).shelf)  # CV045\n"
        "made(session.get(Book, 1, options=given).shelf)  # CV038\n"
        "made(session.get(Shelf, 1).log)  # CV045\n"
        "made(session.get(Book, 1, options=[selectinload(Book.shelf)]).shelf.label)  # CV045"
    )
    first = OBJECTS.count("\n") + HEADER.count("\n") + ROUTE.count("\n") + 1
    known, unknown, crud, hidden, query, nested = check_body(tmp_path, source)
    lazy = "loads lazily, which an async session cannot do"
    assert (
        known.message == f"`book.shelf` reads `Book.shelf`, which {lazy}: the object from line {first} does not have it"
    )
    assert (
        known.fix == "load it with the object: `selectinload(Book.shelf)` in the options of the statement or of `get`"
    )
    assert (known.severity, known.family) == ("edit", "prepare")
    assert unknown.message == (
        f"`session.scalar(stmt).shelf` may read a relationship that is not loaded: some model has one of that name, "
        f"and the class of the object from line {first + 2} is not known"
    )
    assert (unknown.severity, unknown.family) == ("review", "prepare")
    assert unknown.fix == "check that what loads the object loads `shelf` with it"
    assert crud.fix == "load it with the object: `selectinload(Book.shelf)` in the `select_options` of `BooksCRUD`"
    assert hidden.message == (
        f"`session.get(Book, 1, options=given).shelf` reads `Book.shelf`, which {lazy}: "
        f"it is not certain that the object from line {first + 4} has it"
    )
    assert query.fix == "read the related objects with a `select(...)` of their own"
    assert nested.fix == (
        "load it with the object: `.selectinload(Shelf.label)` on the option that loads `Book.shelf`, repeated if that "
        "one goes on, in the options of the statement or of `get`"
    )


IN = "in the options of the statement or of `get`"
UNDER = "`.{}` on the option that loads `{}`, repeated if that one goes on, {}"


@pytest.mark.parametrize(
    ("body", "fix"),
    [
        # An option for the first relationship, whose way of loading a second one would contradict.
        *(
            (
                f"book = session.scalar(select(Book).options({option}))\nreturn book.shelf.label  # CV045",
                UNDER.format("selectinload(Shelf.label)", "Book.shelf", IN),
            )
            for option in ("joinedload(Book.shelf)", "contains_eager(Book.shelf).joinedload(Shelf.books)")
        ),
        (
            (
                "row = session.scalar(select(Volume).options(subqueryload(Volume.parts)))\n"
                "return [part.next.label for part in row.parts]  # CV045 CV045"
            ),
            UNDER.format("selectinload(Part.next).selectinload(Part.label)", "Volume.parts", IN),
        ),
        (
            "return deep.get(entity_id=1, context=ctx).shelf.label  # CV045",
            UNDER.format("selectinload(Shelf.label)", "Book.shelf", "in the `select_options` of `DeepCRUD`"),
        ),
        (
            (
                "stmt = select(Book)\nif flag:\n    stmt = stmt.options(joinedload(Book.shelf))\n"
                "return session.scalar(stmt).shelf.label  # CV038 CV045"
            ),
            UNDER.format("selectinload(Shelf.label)", "Book.shelf", IN),
        ),
        (
            "return session.get(Book, 1).shelf.label  # CV045 CV045",
            f"`selectinload(Book.shelf).selectinload(Shelf.label)` {IN}",
        ),
        (
            (
                "book = session.scalar(select(Book).options(defaultload(Book.shelf).selectinload(Shelf.label)))\n"
                "return book.shelf.label.book  # CV038 CV045"
            ),
            f"`selectinload(Book.shelf).selectinload(Shelf.label).selectinload(Label.book)` {IN}",
        ),
        # What leads back to an object is that object.
        (
            (
                "row = session.get(Volume, 1, options=[selectinload(Volume.parts)])\n"
                "return [part.volume.label for part in row.parts]  # CV045"
            ),
            f"`selectinload(Volume.label)` {IN}",
        ),
        # Two objects, each with the options of its own.
        (
            (
                "book = session.get(Book, 1, options=[selectinload(Book.shelf), selectinload(Book.other)])\n"
                "return (book.shelf if flag else book.other).label  # CV045"
            ),
            " and ".join(UNDER.format("selectinload(Shelf.label)", f"Book.{name}", IN) for name in ("other", "shelf")),
        ),
        (
            (
                "one = session.get(Book, 1)\nbook = one if flag else books.get(entity_id=1, context=ctx)\n"
                "return book.shelf  # CV045"
            ),
            f"`selectinload(Book.shelf)` {IN} and `selectinload(Book.shelf)` in the `select_options` of `BooksCRUD`",
        ),
        # Where the class of one is not known, the option is that of the other.
        ("return (session.scalar(stmt) or session.get(Book, 1)).shelf  # CV038", f"`selectinload(Book.shelf)` {IN}"),
    ],
)
def test_options_that_load_a_relationship(tmp_path: Path, body: str, fix: str) -> None:
    """The entry says which option to add, and after which one when some of them are there."""
    assert f"load it with the object: {fix}" in [entry.fix for entry in check_body(tmp_path, body)]


def test_messages_on_objects_of_an_alias(tmp_path: Path) -> None:
    """An alias has relationships of its own, which the options have to name: a refresh loads them as well."""
    source = (
        "alias = aliased(Book)\nbook = session.scalar(select(alias))\nmade(book.shelf)  # CV045\n"
        "made(session.scalar(select(aliased(Book)).options(joinedload(given.shelf))).shelf.label)  # CV045\n"
        "book = session.scalar(select(alias).options(joinedload(alias.shelf)))\nmade(book.shelf.label)  # CV045"
    )
    fixes = [entry.fix for entry in check_body(tmp_path, source)]
    calls = ('book, ["shelf"]', '..., ["label"]', 'book.shelf, ["label"]')
    assert fixes == [f"load it before, by its name: `await session.refresh({call})`" for call in calls]


def test_lines_of_several_objects(tmp_path: Path) -> None:
    """A read of one of two objects names the lines of both, and is certain where it is for both."""
    first = OBJECTS.count("\n") + HEADER.count("\n") + ROUTE.count("\n") + 1
    source = (
        "one = session.get(Book, 1)\ntwo = session.get(Book, 2)\nthree = session.scalar(select(Book))\n"
        "made((two if flag else one).shelf)  # CV045\nmade((one or three).other)  # CV045\n"
        "four = session.get(Book, 4)\nfive = session.get(Book, 5, options=given)\nmade((four or five).shelf)  # CV038\n"
        "six = session.get(Book, 6)\nseven = session.scalar(stmt)\nmade((six or seven).shelf)  # CV038"
    )
    both, known, hidden, unknown = check_body(tmp_path, source)
    assert both.message.endswith(f"the object from line {first} or {first + 1} does not have it")
    assert known.message.endswith(f"the object from line {first} or {first + 2} does not have it")
    doubt = "it is not certain that the object from line {} or {} has it"
    assert hidden.message.endswith(doubt.format(first + 5, first + 6))
    assert unknown.message.endswith(doubt.format(first + 8, first + 9))
    assert unknown.message.startswith("`(six or seven).shelf` reads `Book.shelf`, which loads lazily")


def test_messages_on_objects_that_no_query_gives(tmp_path: Path) -> None:
    """They have to be loaded by name after the flush, and the assignment of a collection is a read."""
    source = (
        "book = Book()\nsession.add(book)\nsession.flush()\nmade(book.labels)  # CV045\n"
        "session.get(Shelf, 1).books = []  # CV045\nbook.title = 'x'\nsession.expire(book)\nbook.shelf  # CV037\n"
        "book.labels = []  # CV037\nbook.title = 'y'\nsession.flush()\nbook.size  # CV037"
    )
    first = OBJECTS.count("\n") + HEADER.count("\n") + ROUTE.count("\n") + 1
    eager, assigned, expired, replaced, flushed = check_body(tmp_path, source)
    assert eager.message == (
        "`book.labels` reads `Book.labels`, which only a query loads, and an async session sends none on access: "
        f"the object from line {first} does not have it"
    )
    assert eager.fix == 'load it before, by its name: `await session.refresh(book, ["labels"])`'
    assert assigned.message == (
        "`session.get(Shelf, 1).books` reads `Shelf.books`, which loads lazily, which an async session cannot do: "
        f"the object from line {first + 4} does not have it"
    )
    assert expired.fix == (
        'load it again before it is read, as with `await session.refresh(book, ["shelf"])`, '
        "or keep the value in a variable from before"
    )
    assert expired.message == (
        f"`book.shelf` is read after `session.expire(book)` on line {first + 6}, which may have removed its value: "
        "an async session cannot load it on access"
    )
    assert replaced.message == expired.message.replace("book.shelf", "book.labels")
    assert flushed.message == (
        f"`book.size` is read after `session.flush()` on line {first + 10}, which may leave the value that the "
        "database made there: an async session cannot load it on access"
    )
    assert flushed.fix == 'load it after the flush, as with `await session.refresh(book, ["size"])`'


KWIK_MODELS = (
    "from kwik.crud import crud_permissions, crud_roles\nfrom kwik.models import ApiKey, Permission, Role, User\n"
)


@pytest.mark.parametrize(
    "body",
    [
        "user = session.get(User, 1)\nreturn user.name, user.roles  # CV045",
        "return [role.permissions for role in session.get(User, 1).roles]  # CV045 CV045",
        "return session.get(Role, 1).users, session.get(Permission, 1).roles  # CV045 CV045",
        "return session.get(User, 1, options=[selectinload(User.roles)]).roles",
        "return session.get(User, 1, options=[selectinload(User.roles)]).roles[0].permissions  # CV045",
        "return session.get(ApiKey, 1).user.roles  # CV045",
        "return session.scalar(stmt).permissions, session.scalar(stmt).user  # CV038",
        "user = User(name='x')\nsession.add(user)\nsession.flush()\nreturn user.roles  # CV045",
        "session.get(User, 1).roles = []  # CV045",
        "return crud_users.get(entity_id=1, context=ctx).roles  # CV045",
        "return crud_users.create(obj_in=1, context=ctx).roles  # CV045",
        "return crud_users.get_by_email(email='x', context=ctx).roles  # CV045",
        "return crud_roles.get_by_name(name='x', context=ctx).users  # CV045",
        "return crud_users.get_multi(context=ctx)[1][0].roles  # CV045",
        "return crud_users.delete(entity_id=1, context=ctx).roles",
        "return crud_users.get_roles(user=given, context=ctx)[0].permissions  # CV045",
        "return [user.roles for user in crud_roles.get_users_with(role=given, context=ctx)]  # CV045",
        "return crud_users.get_permissions(user=given, context=ctx)[0].roles  # CV045",
        "return crud_permissions.purge_all_roles(permission_id=1, context=ctx).roles  # CV045",
        # This one gives back the user that it gets.
        "return crud_users.is_active(session.get(User, 1)).roles  # CV045",
        "user = session.get(User, 1)\nuser = crud_users.is_active(user=user)\nreturn user.roles  # CV045",
        "return crud_users.is_active(ctx.user).roles  # CV045",
        "return crud_users.is_active(session.get(User, 1, options=[selectinload(User.roles)])).roles",
        "return crud_users.is_active(given).roles, crud_users.is_active(**given).roles",
        "return crud_users.get(session.get(User, 1, options=[selectinload(User.roles)]), context=ctx).roles  # CV045",
        # And these the role, with what it has.
        *(
            f"role = crud_roles.get(entity_id=1, context=ctx)\nrole = crud_roles.{method}(role=role, context=ctx)\n"
            "return role.user_count, role.permissions  # CV045"
            for method in (
                *("assign_user", "assign_permission", "remove_user", "remove_permission"),
                *("remove_all_users", "remove_all_permissions"),
            )
        ),
        (
            "role = session.get(Role, 1, options=[selectinload(Role.permissions)])\n"
            "role = crud_roles.assign_user(role=role, user=given, context=ctx)\n"
            "return role.permissions, role.user_count, role.users  # CV045"
        ),
        "return crud_roles.assign_user(role=given, user=given, context=ctx).users",
        "return crud_roles.assign_user(**given).users",
        # The property of a user that reads its roles and their permissions.
        "return session.get(User, 1).permissions  # CV045",
        "return session.get(User, 1, options=[selectinload(User.roles)]).permissions  # CV045",
        "return session.get(User, 1, options=[joinedload(User.roles).selectinload(Role.permissions)]).permissions",
        "user = session.get(User, 1)\nsession.refresh(user, ['roles'])\nreturn user.permissions  # CV038",
        (
            "user = session.get(User, 1, options=[selectinload(User.roles).selectinload(Role.permissions)])\n"
            "return [permission.roles for permission in user.permissions]  # CV045"
        ),
        "return crud_users.get(entity_id=1, context=ctx).permissions, User.permissions  # CV045",
        # The count of the users of a role, a column that no query loads by itself.
        "return session.get(Role, 1).user_count  # CV045",
        "return session.get(Role, 1, options=[undefer(Role.user_count)]).user_count",
        "return session.get(Role, 1, options=[undefer(Role.name), undefer('*')]).user_count  # CV038",
        "role = session.get(Role, 1)\nsession.refresh(role, ['user_count'])\nreturn role.user_count",
        "role = Role(name='x')\nsession.add(role)\nsession.flush()\nreturn role.user_count  # CV045",
        (
            "user = session.get(User, 1, options=[selectinload(User.roles).undefer(Role.user_count)])\n"
            "return user.roles[0].user_count"
        ),
        "return crud_roles.get(entity_id=1, context=ctx).user_count",
        "return crud_users.get_roles(user=given, context=ctx)[0].user_count",
        "role = crud_roles.get(entity_id=1, context=ctx)\nsession.refresh(role)\nreturn role.user_count  # CV045",
    ],
)
def test_relationships_of_the_models_of_kwik(tmp_path: Path, body: str) -> None:
    """In 2.0 they are loaded only by who asks for them, and each read of another one raises."""
    check_body(tmp_path, body, before=KWIK_MODELS)


COUNTS = (
    "from sqlalchemy.orm import column_property\n"
    "def count_of(model):\n    return column_property(func.count(model), deferred=True)\n"
    "def name_of(model):\n    return column_property(model.name)\n"
)
TEXTS = (
    "from kwik.models import Base\nfrom sqlalchemy.orm import Mapped, column_property, deferred, mapped_column\n"
    "from sqlalchemy.orm import relationship\nfrom app.counts import count_of, name_of\n"
    "class Page(Base):\n    id: Mapped[int] = mapped_column(primary_key=True)\n    title: Mapped[str]\n"
    "    body: Mapped[str] = mapped_column(deferred=True)\n    note: Mapped[str] = deferred(mapped_column())\n"
    "    long: Mapped[str] = mapped_column(deferred_group='texts')\n"
    "    raising: Mapped[str] = mapped_column(deferred=True, deferred_raiseload=True)\n"
    "    counted: Mapped[int] = count_of(Base)\n    named: Mapped[str] = name_of(Base)\n"
    "    upper: Mapped[str] = column_property(func.upper('title'), deferred=True)\n"
    "class Part(Base):\n    page_id: Mapped[int]\n    page: Mapped[Page] = relationship()\n    note: Mapped[str]\n"
)
PAGES = (
    "from sqlalchemy import select\nfrom sqlalchemy.orm import load_only, selectinload, undefer, undefer_group\n"
    "from app.texts import Page, Part\n"
)


@pytest.mark.parametrize(
    "body",
    [
        *(f"return session.get(Page, 1).{name}  # CV045" for name in ("body", "note", "long", "counted", "upper")),
        "return [page.body for page in session.scalars(select(Page))]  # CV045",
        "return session.get(Part, 1, options=[selectinload(Part.page)]).page.body  # CV045",
        "return session.get(Page, 1, options=[load_only(Page.title)]).body  # CV045",
        "return session.get(Page, 1, options=[undefer_group('others')]).long  # CV045",
        "page = Page(title='x')\nsession.add(page)\nsession.flush()\nreturn page.body  # CV045",
        # Only pages have a name like this, and no one else.
        "return session.get(given, 1).body  # CV038",
        "return hasattr(session.get(Page, 1), given)  # CV038",
        # What loads them, and what they do not say.
        *(
            f"page = session.get(Page, 1, options=[{option}])\nreturn page.{name}"
            for option, name in (
                ("undefer(Page.body)", "body"),
                ("undefer(Page.counted)", "counted"),
                ("load_only(Page.title, Page.body)", "body"),
                ("undefer_group('texts')", "long"),
            )
        ),
        "return session.get(Part, 1, options=[selectinload(Part.page).undefer(Page.body)]).page.body",
        "return session.get(Part, 1, options=[selectinload(Part.page).load_only(Page.body)]).page.body",
        "page = session.get(Page, 1)\nsession.refresh(page, ['body', 'counted'])\nreturn page.body, page.counted",
        "page = session.get(Page, 1)\npage.body = 'x'\nreturn page.body",
        "page = Page(title='x', body='y')\nsession.add(page)\nsession.flush()\nreturn page.body",
        "page = Page(title='x')\nreturn page.body",
        "return session.get(Page, 1).title, session.get(Page, 1).named",
        "return session.scalar(select(Page.body)), session.scalars(select(Page.body)).all()",
        "return session.get(Page, 1).raising",  # as in 1.x
        "return session.get(given, 1).note",  # another model has such a column, too
        "return given.body",
    ],
)
def test_deferred_columns_are_read_like_relationships(tmp_path: Path, body: str) -> None:
    """An async session loads none on access, whatever makes the column, and `undefer` or a refresh does."""
    source = f"{PAGES}{ROUTE}{indent(body, '    ').strip()}\n"
    check(tmp_path, source, texts=TEXTS, counts=COUNTS)


def test_what_is_said_of_a_deferred_column(tmp_path: Path) -> None:
    """The option is the one for a column, and a new object needs no value for one."""
    source = (
        f"{PAGES}{ROUTE}made(session.get(Page, 1).counted)  # CV045\n"
        "    made(session.get(given, 1).body)  # CV038\n    page = Page(title='x')\n    session.add(page)\n"
        "    session.flush()\n    return shown(page)\n"
        "def shown(page: Page):\n    return page.body  # CV045\n"
    )
    known, unknown, new = check(tmp_path, source, texts=TEXTS, counts=COUNTS)
    line = known.line
    assert known.message == (
        "`session.get(Page, 1).counted` reads `Page.counted`, which is a deferred column, and an async session loads "
        f"none on access: the object from line {line} does not have it"
    )
    assert known.fix == ("load it with the object: `undefer(Page.counted)` in the options of the statement or of `get`")
    assert unknown.message == (
        "`session.get(given, 1).body` may read a deferred column that is not loaded: some model has one of that name, "
        f"and the class of the object from line {line + 1} is not known"
    )
    assert new.fix == (
        'in `app.m.route`, after the flush, load it by its name: `await session.refresh(page, ["body"])`'
    )


MEMBER = (
    "class Member(User):\n    book: Mapped[Book] = relationship()\n    boss: Mapped[User] = relationship()\n"
    "    @property\n    def chief(self) -> User: ...\n"
)
SERVICE = (
    "class Service:\n    def __init__(self, user: User, ctx: Context):\n        self.user = user\n"
    "        self.ctx = ctx\n        self.actor: User = user\n"
)


@pytest.mark.parametrize(
    "body",
    [
        # The user of a context, whatever name it has.
        "return ctx.user.name, ctx.user.roles  # CV045",
        "user = ctx.user\nmade(user.roles)  # CV045\nreturn ctx.user.roles",
        "return [role.permissions for role in ctx.user.roles]  # CV045 CV045",
        "return ctx.user.permissions  # CV045",
        "return ctx.user.permissions, ctx.user.roles  # CV045 CV045",
        "if ctx.user and ctx.user.roles:  # CV045\n    return ctx.user.roles",
        "return [user.roles for user in (ctx.user, ctx.user)]  # CV045",
        (
            "if flag:\n    made(ctx.user.roles)  # CV045\nelse:\n    made(ctx.user.roles)  # CV045\n"
            "return ctx.user.roles"
        ),
        # Loaded by its name.
        "session.refresh(ctx.user, ['roles'])\nreturn ctx.user.roles",
        "session.refresh(ctx.user, ['roles'])\nuser = ctx.user\nreturn user.roles",
        "user = ctx.user\nsession.refresh(ctx.user, ['roles'])\nreturn user.roles",
        "user = ctx.user\nsession.refresh(user, ['roles'])\nreturn ctx.user.roles",
        "session.refresh(ctx.user, ['name'])\nreturn ctx.user.roles  # CV045",
        "session.refresh(ctx.user)\nreturn ctx.user.roles  # CV045",
        "if flag:\n    session.refresh(ctx.user, ['roles'])\nreturn ctx.user.roles  # CV038",
        "if flag:\n    session.refresh(user, ['roles'])\n    made(user.roles)\nreturn user.roles  # CV038",
        "if flag:\n    session.expire(user)\nreturn user.name  # CV037",
        "if flag:\n    session.expire_all()\nreturn user.name, ctx.user.name  # CV037 CV037",
        "if flag:\n    made()\nelse:\n    session.expire_all()\nreturn ctx.user.name  # CV037",
        # A method that is not known passes the options of a statement on.
        (
            "stmt = user.visible(select(Book).options(joinedload(Book.other)))\nbook = session.scalar(stmt)\n"
            "return book.other, book.shelf  # CV038"
        ),
        "session.refresh(ctx.user, ['roles'])\nreturn ctx.user.permissions  # CV038",
        (
            "session.refresh(ctx.user, ['roles'])\nfor role in ctx.user.roles:\n"
            "    session.refresh(role, ['permissions'])\nreturn [role.permissions for role in ctx.user.roles]"
        ),
        (
            "session.refresh(user, ['roles'])\nfor role in user.roles:\n    session.refresh(role, ['permissions'])\n"
            "made(user.permissions)\nsession.expire_all()\nsession.refresh(user, ['roles'])\n"
            "return user.permissions  # CV038"
        ),
        "session.refresh(key.user, ['roles'])\nreturn key.user.roles",
        (
            "found = session.get(User, 1, options=[selectinload(User.roles).selectinload(Role.permissions)])\n"
            "session.expire_all()\nreturn found.permissions  # CV045"
        ),
        # Expired like any other object.
        "session.expire_all()\nreturn ctx.user.name  # CV037",
        "made(ctx.user.name)\nsession.expire_all()\nreturn ctx.user.name  # CV037",
        "session.expire(ctx.user, ['name'])\nreturn ctx.user.id, ctx.user.name  # CV037",
        "session.expire(user)\nreturn user.name  # CV037",
        # A context that the function makes, or gets from elsewhere, may have a user with its roles.
        "own = Context(session=session, user=given)\nreturn own.user.roles  # CV038",
        "ctx = Context(session=session, user=given)\nreturn ctx.user.roles  # CV038",
        "return shared.user.roles  # CV038",
        "return [one.user.roles for one in [ctx]]",
        # Any other object of a class that is certain.
        "return user.roles, user.name  # CV038",
        "return user.permissions  # CV038",
        "made(user.roles)  # CV038\nuser = given\nreturn user.roles",
        "return [user.roles for user in team]  # CV038",
        # One object under two names, and two objects that the same place gives.
        "other = user\nsession.refresh(user, ['roles'])\nreturn other.roles",
        "other = user\nsession.expire(other)\nreturn user.name  # CV037",
        "one, two = team[0], team[1]\nsession.refresh(one, ['roles'])\nreturn two.roles  # CV038",
        (
            "session.refresh(user, ['roles'])\none, two = user.roles[0], user.roles[1]\n"
            "session.refresh(one, ['permissions'])\nreturn two.permissions  # CV038"
        ),
        "for user in team:\n    session.refresh(user, ['roles'])\nreturn team[0].roles",
        "return actor.roles, resolved.roles  # CV038 CV038",
        "return maybe.roles if maybe else None  # CV038",
        "return role.users, role.permissions, role.user_count  # CV038 CV038",
        "return permission.roles  # CV038",
        "return key.user.roles  # CV038",
        "return service.user.roles, service.actor.roles  # CV038 CV038",
        "return service.ctx.user.roles  # CV045",
        "return load_user(session).roles  # CV038",
        "made(load_user(session).roles)  # CV038\nreturn load_user(session).roles  # CV038",
        "load_user(session)\nreturn made().x.roles",
        "if flag:\n    session.refresh(user, ['roles'])\n    me = user\nreturn me.roles",
        "found = load_user(session)\nreturn found.roles  # CV038",
        "found = load_user(session)\ndef inner():\n    return found.roles  # CV038\nreturn inner()",
        "user = given\nreturn user.roles",
        "session.refresh(user, ['roles'])\nreturn user.roles",
        "session.refresh(user, ['roles'])\nuser = load_user(session)\nreturn user.roles  # CV038",
        (
            "session.refresh(service.user, ['roles'])\nmade(service.user.roles)\nservice.user = given\n"
            "return service.user.roles  # CV038"
        ),
        "session.refresh(service.user, ['roles'])\nservice = Service(given, ctx)\nreturn service.user.roles  # CV038",
        # Relationships of the project load as its own code says, which is not in sight.
        "return member.roles, member.book, member.boss.roles  # CV038 CV038",
        "return member.chief.roles  # CV038",
        "return book.shelf, book.shelf.label",
        # No object of a model of kwik, or one that is known.
        "return given.roles, [user.roles for user in given]",
        "return User.roles, select(User.roles)",
        "user = session.get(User, 1, options=[selectinload(User.roles)])\nreturn user.roles",
        "return actor.roles if (actor := session.get(User, 1)) else None  # CV045",
    ],
)
def test_relationships_of_kwik_on_any_object(tmp_path: Path, body: str) -> None:
    """In 2.0 they raise on an object that comes from elsewhere as well, unless it was loaded with them."""
    source = (
        f"{OBJECTS}{KWIK_MODELS}from app.models import Member\n"
        "from kwik.dependencies import current_user, resolved_user\n"
        "shared = Context(session=made, user=made)\n"
        "def load_user(session: Session) -> User:\n    return session.scalar(made)\n"
        f"@router.get('/user')\ndef use_user(session: Session):\n    load_user(session)\n{SERVICE}"
        f"{GET}def route(\n    session: Session, ctx: Context, flag: bool, given, user: User, actor: current_user,\n"
        "    resolved: resolved_user, role: Role, permission: Permission, key: ApiKey, service: Service,\n"
        f"    member: Member, book: Book, team: list[User], maybe: User | None = None,\n):\n{indent(body, '    ')}\n"
    )
    check(tmp_path, source, models=f"{MODELS}from kwik.models import User\n{MEMBER}", crud=CRUD)


@pytest.mark.parametrize(
    "body",
    [
        # What raises does so in any session.
        "return user.roles, ctx.user.roles  # CV038 CV045",
        "return session.get(User, 1).roles, session.get(User, 1).permissions  # CV045 CV045",
        "return [user.roles for user in session.scalars(select(User))]  # CV045",
        "user = User(name='x')\nsession.add(user)\nsession.flush()\nreturn user.roles  # CV045",
        "return session.get(Member, 1).book, session.get(Member, 1).boss.roles  # CV045",
        "return session.get(User, 1, options=[selectinload(User.roles)]).roles",
        "session.refresh(user, ['roles'])\nreturn user.roles",
        # Everything else loads on access there.
        (
            "book = session.get(Book, 1)\nmade(book.shelf, book.labels)\nbook.title = 'x'\nsession.flush()\n"
            "made(book.changed)\nsession.expire(book)\nmade(book.title)\nsession.expire_all()\nreturn book.title"
        ),
        "return session.get(Role, 1).user_count, session.get(given, 1).roles",
        # The call of a coroutine there has an entry of its own.
        "return crud_users.get(entity_id=1, context=ctx).roles",
    ],
)
@pytest.mark.parametrize("stays_sync", [True, False])
def test_relationships_of_kwik_in_code_with_a_sync_session(tmp_path: Path, body: str, *, stays_sync: bool) -> None:
    """They raise there as well, in a function that stays sync, and with a sync session in the event loop."""
    if stays_sync:
        start = "def main(session: Session, user: User, ctx: Context, given):"
    elif "crud_users" in body:
        body, start = "...", "def main():"
    else:
        body = f"with Session(eng) as session:\n{indent(body, '    ')}"
        start = f"{GET}def main(user: User, ctx: Context, given):"
    uses_session = "session" in body
    source = (
        f"{OBJECTS}{KWIK_MODELS}from app.models import Member\n{start}{'  # CV021' if uses_session else ''}\n"
        f"{indent(body, '    ')}\n"
    )
    files = {"models": f"{MODELS}from kwik.models import User\n{MEMBER}", "crud": CRUD}
    check(tmp_path, "" if stays_sync else source, **files, **({"kept": source} if stays_sync else {}))


def test_objects_of_a_crud_class_for_a_model_of_kwik(tmp_path: Path) -> None:
    """Its methods are read in sync code too, and only the classes of kwik load the count of the users of a role."""
    crud = (
        "from kwik.crud import AutoCRUD, UserCtx\nfrom kwik.crud.roles import CRUDRole\nfrom sqlalchemy import select\n"
        "from sqlalchemy.orm import selectinload\nfrom kwik.crud.users import _CRUDUsers\n"
        "from kwik.models import Role, User\nclass Roles(AutoCRUD[UserCtx, Role, BaseModel, BaseModel, int]):\n"
        "    name = 'roles'\nroles = Roles()\n"
        "class OwnRoles(CRUDRole): ...\nown = OwnRoles()\n"
        "class Users(_CRUDUsers):\n    select_options = (selectinload(User.roles),)\nusers = Users()\n"
    )
    source = (
        "from app.crud import own, roles, users\n"
        f"{GET}def route(ctx: Context):\n    made(own.get(entity_id=1, context=ctx).user_count)\n"
        "    made(roles.get(entity_id=1, context=ctx).user_count)  # CV045\n"
        "    made(users.get(entity_id=1, context=ctx).roles)\n"
        "    made(users.get_roles(user=ctx.user, context=ctx)[0].permissions)  # CV045\n"
        "    return users.get_by_email(email='x', context=ctx).roles  # CV038\n"
    )
    kept = (
        "from app.kept_crud import roles\ndef main(session: Session):\n    return roles.find(session).users  # CV045\n"
    )
    tool = '[tool.kwik-migrate]\nkeep_sync = ["app.kept", "app.kept_crud"]\n'
    find = "    def find(self, session: Session):\n        return session.scalar(select(Role))\n"
    kept_crud = crud.replace("    name = 'roles'\n", find)
    check(tmp_path, source, tool=tool, crud=crud, kept=kept, kept_crud=kept_crud)


def test_relationships_of_kwik_in_a_function_that_run_sync_calls(tmp_path: Path) -> None:
    """The session that SQLAlchemy gives it is a sync one."""
    source = (
        "def read(session: Session):\n    return session.get(User, 1).roles  # CV045\n"
        "async def go(session: Session):\n    return await session.run_sync(read)\n"
    )
    check(tmp_path, KWIK_MODELS + source)


def test_relationships_of_kwik_in_a_test(tmp_path: Path) -> None:
    """The fixtures of kwik give users with everything loaded, and what a test loads is like any other object."""
    tests = (
        "def test_one(session, admin_user: User, admin_context: Context):\n    assert admin_user.roles\n"
        "    assert [role.permissions for role in admin_context.user.roles]\n    assert admin_user.permissions\n"
        "    assert session.get(User, 1).roles  # CV045\n"
        "def test_two(sync_session, regular_user: User):\n    assert regular_user.roles\n"
        "    assert sync_session.get(User, 1).roles  # CV045\n"
        "def test_three(session, regular_user: User):\n    session.expire_all()\n"
        "    assert regular_user.name  # CV037\n"
    )
    check(tmp_path, LOAD, KWIK_MODELS + tests)


IN_TESTS = (
    "import pytest\nfrom app import service\nfrom app.crud import books\nfrom app.models import Book, Shelf\n"
    "from kwik.crud import AutoCRUD, UserCtx\nfrom sqlalchemy import select\n"
    "@pytest.fixture\ndef book_factory(session):\n    def _make(title='a'):\n        book = Book(title=title)\n"
    "        session.add(book)\n        session.flush()\n        return book\n    return _make\n"
    "@pytest.fixture\ndef book(book_factory):\n    return book_factory()\n"
    "@pytest.fixture\ndef stock(session, book):\n    shelf = Shelf(name='a')\n    session.add(shelf)\n"
    "    session.flush()\n    yield shelf, book\n"
    "@pytest.fixture\ndef shelf(stock):\n    return stock[0]\n"
    "@pytest.fixture\ndef create(admin_context):\n    def _create(title):\n"
    "        return books.create(obj_in=title, context=admin_context)\n    return _create\n"
    "@pytest.fixture\ndef created(create):\n    return create('a')\n"
    "class ShelvesCRUD(AutoCRUD[UserCtx, Shelf, BaseModel, BaseModel, int]):\n"
    "    def create(self, *, obj_in, context: UserCtx) -> Shelf:\n"
    "        return context.session.scalar(select(Shelf))\nshelves = ShelvesCRUD()\n"
    "@pytest.fixture\ndef found(admin_context):\n    return shelves.create(obj_in=1, context=admin_context)\n"
)
"""Fixtures of a project that give objects whose class no annotation names."""
SAVE = "def save(session: Session, one):\n    session.add(one)\n    session.flush()\n    return one\n"
GET_ONE = "books.get(entity_id=1, context=admin_context)"
GET_KEY = GET_ONE.replace("1", "key")
GET_NEW = GET_ONE.replace("1", "new.id")
GET_UPDATED = "books.update(entity_id=book.id, obj_in={}, context=admin_context)"


@pytest.mark.parametrize(
    "body",
    [
        "book = book_factory()\nsession.expire_all()\nassert book.id  # CV037\nassert book.title and book.id  # CV037",
        "session.expire_all()\nassert book.title  # CV037",
        "assert book.title\nsession.expire_all()\nassert book.shelf  # CV037",
        "shelf, book = stock\nsession.expire_all()\nassert shelf.name == book.title  # CV037 CV037",
        "session.expire_all()\nassert stock[1].title and shelf.name  # CV037 CV037",
        "found = [book_factory(one) for one in 'ab']\nsession.expire_all()\nassert [x.title for x in found]  # CV037",
        "if made():\n    session.expire_all()\nassert book.title  # CV037",
        "book = create('a')\nsession.expire_all()\nassert book.title and created.title  # CV037 CV037",
        "found = [create(one) for one in 'ab']\nsession.expire_all()\nassert [x.title for x in found]  # CV037",
        "session.expire_all()\nassert created.text()",
        "session.expire(book)\nassert book.title  # CV037",
        "session.expire(book, ['title'])\nassert book.id and book.title  # CV037",
        "session.expire_all()\nother = book_factory()\nassert other.title and book.title  # CV037",
        # What the session has deleted, or got later, and what no expiration removes.
        "books.delete(entity_id=book.id, context=admin_context)\nsession.expire_all()\nassert made(book.id)",
        "session.expire_all()\nbook = book_factory()\nassert book.title",
        "session.expire_all()\nassert book.text() and book.LIMIT",
        # Loaded again, by a statement, a CRUD class, the application or a request; a relationship is not.
        "session.expire_all()\nsession.refresh(book)\nassert book.title",
        "session.expire_all()\nassert session.get(Book, 1).title == book.title\nassert book.shelf  # CV037",
        *(
            "found = [book_factory(one) for one in 'ab']\nsession.expire_all()\nfor one in found:\n"
            f"    session.refresh({what})\nassert [x.title for x in found]\nassert found[0].size  # CV037"[:end]
            for what, end in (("one, ['title']", None), ("one", -len("\nassert found[0].size  # CV037")))
        ),
        "session.expire_all()\nsession.scalars(select(Book)).all()\nassert book.title",
        "session.expire_all()\nbooks.get(entity_id=1, context=admin_context)\nassert book.title",
        "session.expire_all()\nassert service.find(session, 1).title == book.title",
        "session.expire_all()\nservice.publish(session, 1)\nassert book.title",
        "session.expire_all()\nservice.Shop(session).publish(1)\nassert book.title",
        "session.expire_all()\nclient.get('/')\nassert book.title",
        "session.expire_all()\nassert made(Out.model_validate(book))  # CV037",
        "session.expire_all()\nclient.get('/')\nassert Out.model_validate(book)",
        "session.expire_all()\nsession.get(Book, 1)\nassert Out.model_validate(book)",
        "session.expire(book)\nsession.get(Book, 1)\nassert book.title",
        # Not by one of another class, by a value, or by a new one.
        "session.expire_all()\nbooks.create(obj_in=1, context=admin_context)\nassert book.title  # CV037",
        "session.expire_all()\nsession.get(Shelf, 1)\nassert book.title  # CV037",
        "session.expire_all()\nsession.scalars(select(Book.title)).all()\nassert book.title  # CV037",
        # Nor by a load of another object, by the ``id`` of that or by another number.
        *(
            f"{before}\nassert one.title != other.title  # CV037"
            for before in (
                f"one = {GET_ONE}\nsession.expire(one)\nother = {GET_ONE.replace('1', '2')}",
                "one = session.get(Book, 'a')\nsession.expire_all()\nother = session.get_one(Book, 'b')",
                f"one, new = book, book_factory()\nsession.expire(one)\nother = {GET_NEW}",
                f"one, new = book_factory(), book_factory()\nkey = new.id\nsession.expire_all()\nother = {GET_KEY}",
                f"one, _, key = book, 1, created.id\nsession.expire_all()\nother = {GET_KEY}",
                f"new = {GET_ONE}\none, key = session.get(Book, 2), new.id\nsession.expire_all()\nother = {GET_KEY}",
            )
        ),
        # But by one with its own, whatever name that has, and by one that may have it.
        *(
            f"{before}\nassert one.title"
            for before in (
                f"one = {GET_ONE}\nsession.expire(one)\nsession.get(Book, 1)",
                f"key = 1\none = {GET_KEY}\nsession.expire_all()\n{GET_ONE}",
                f"one = {GET_KEY}\nsession.expire_all()\n{GET_KEY}",
                f"one = new = book_factory()\nkey = new.id\nsession.expire_all()\n{GET_KEY}",
                f"one = book_factory()\nkey, _ = one.id, 1\nsession.expire_all()\n{GET_KEY}",
                f"new = {GET_ONE}\none, key = session.get(Book, 1), new.id\nsession.expire_all()\n{GET_KEY}",
                f"new = book_factory()\nkey = new.id\none = {GET_NEW}\nsession.expire_all()\n{GET_KEY}",
                f"one = {GET_ONE}\nfor key in (1, 2):\n    session.expire_all()\n    {GET_KEY}",
                f"one = {GET_ONE}\nkey = 2\nkey = made()\nsession.expire_all()\n{GET_KEY}",
                f"one = {GET_ONE}\nsession.expire_all()\nsession.get(Book, made(2))",
                f"one = {GET_ONE}\nkey = shelf.name\nsession.expire_all()\n{GET_KEY}",
                (
                    "found = [book_factory(x) for x in 'ab']\nkeys = [x.id for x in found]\nsession.expire_all()\n"
                    f"for key in keys:\n    {GET_KEY}\none = found[0]"
                ),
            )
        ),
        # The key was read before the expiration, with whatever leads to it.
        *(
            f"key = {read}.id\nsession.expire_all()\n{load}\nassert {lost}  # CV037"
            for read, load, lost in (
                ("book.shelf", "session.get(Shelf, key)", "book.shelf"),
                ("shelf.books[0]", GET_KEY, "shelf.books"),
                ("session.get(Shelf, 1)", GET_KEY, "shelf.name"),
            )
        ),
        # One object has many names, and may be what any query gives, or a relationship.
        *(
            f"{before}\nsession.expire_all()\nsession.get({model}, key)\nassert one.id"
            for before in (
                "one, key = book, stock[1].id",
                "_, one = stock\nkey = book.id",
                "one, key = stock[0], shelf.id",
                "one, key = book.shelf, shelf.id",
                "one, key = save(session, book), book.id",
                "new = Book()\none = save(session, new)\nkey = new.id",
                f"one = {GET_UPDATED}\nkey = book.id",
                "one = books.get_titled(title='a', context=admin_context)\nkey = book.id",
                "one = session.scalar(select(Book))\nkey = book.id",
                "one = books.get_multi(context=admin_context)[1][0]\nkey = book.id",
                f"one = {GET_ONE}\nkey = book.id",
                "one = book_factory()\none = book\nkey = one.id\none = stock[1]",
                "one, key = found, shelf.id",
            )
            for model in ("Shelf" if "shelf" in before else "Book",)
        ),
        # What two places make are two objects.
        *(
            f"{before}\nsession.expire_all()\nsession.get(Book, key)\nassert one.id  # CV037"
            for before in (
                "one, key = stock[1], created.id",
                "_, one = stock\nkey = save(session, Book()).id",
                "one, key = save(session, Book()), save(session, Book()).id",
                "one, new = save(session, Book()), Book()\nsession.add(new)\nsession.flush()\nkey = new.id",
                f"one = {GET_UPDATED}\nkey = created.id",
                "one = book\none = book_factory()\nkey = one.id\none = book",
            )
        ),
    ],
)
def test_an_object_of_a_fixture_that_is_expired(tmp_path: Path, body: str) -> None:
    """A test holds it by a name whose class only the fixtures show, and an async session does not load it on access."""
    requests = "session, client, admin_context, book_factory, book, stock, shelf, create, created, found"
    used = [name for name in requests.split(", ") if re.search(rf"\b{name}\b", body)]
    tests = f"{IN_TESTS}{SAVE * ('save(' in body)}def test_one({', '.join(used)}):\n{indent(body, '    ')}\n"
    service = (
        "from app.models import Book\ndef find(session: Session, key):\n    return session.get(Book, key)\n"
        "def publish(session: Session, key):\n    find(session, key).title = 'b'\n    session.flush()\n"
        "class Shop:\n    def __init__(self, session: Session):\n        self.session = session\n"
        "    def publish(self, key):\n        publish(self.session, key)\n"
        f"{GET}def route(session: Session):\n    publish(session, 1)\n    Shop(session).publish(1)\n"
    )
    check(tmp_path, LOAD, tests, models=MODELS, crud=CRUD, service=service)


WORLD = """
def make_book(session: Session) -> Book:
    book = Book(title='a')
    session.add(book)
    session.flush()
    return book
class World:
    def __init__(self, session: Session):
        self.session = session
        self.book = None
    def fresh(self) -> Book:
        book = make_book(self.session)
        self.last = book
        return book
    def keep(self) -> Book:
        self.kept = make_book(self.session)
        return self.kept
    def once(self) -> Book:
        if self.book is None:
            self.book = make_book(self.session)
        return self.book
def given(world: World) -> Book:
    return world.fresh()
@pytest.fixture
def world(session):
    return World(session)
"""


@pytest.mark.parametrize(
    ("before", "read"),
    [
        ("one = world.fresh()\nkey = one.id", "world.last.title"),
        ("one = world.fresh()\nkey = world.last.id", "one.title"),
        ("one = world.keep()\nkey = one.id", "world.kept.title"),
        ("one, key = world.once(), world.once().id", "one.title"),
        ("one = given(world)\nkey = one.id", "world.last.title"),
        # Two calls make two objects.
        ("one, key = world.fresh(), world.fresh().id", "one.title  # CV037"),
        ("one, key = world.once(), make_book(session).id", "world.book.title  # CV037"),
        ("one, key = world.once(), world.keep().id", "one.title  # CV037"),
    ],
)
def test_an_expired_object_that_an_attribute_keeps_too(tmp_path: Path, before: str, read: str) -> None:
    """It is one object, also when a method of the tests gives it, which may have made it in another call."""
    body = f"{before}\nsession.expire_all()\nsession.get(Book, key)\nassert {read}"
    tests = f"{IN_TESTS}{WORLD}def test_one(session, world: World):\n{indent(body, '    ')}\n"
    check(tmp_path, LOAD, tests, models=MODELS, crud=CRUD, service="")


@pytest.mark.parametrize(
    "around",
    [
        "return around(book_factory, n - 1)[0]",
        "one, _ = around(book_factory, n - 1)\n        return one",
    ],
)
def test_a_function_that_takes_an_item_of_what_it_gives_itself(tmp_path: Path, around: str) -> None:
    """No place makes that object, and the entries of the rest of the project are as without it."""
    body = (
        "one, key = around(book_factory, 1), book.id\nsession.expire_all()\nsession.get(Book, key)\n"
        "assert one.title\nsession.expire(book)\nassert book.title  # CV037"
    )
    tests = (
        f"{IN_TESTS}def make_pair(book_factory):\n    return book_factory(), book_factory()\n"
        f"def around(book_factory, n) -> Book:\n    if n:\n        {around}\n    return make_pair(book_factory)[1]\n"
        f"def test_one(session, book_factory, book):\n{indent(body, '    ')}\n"
    )
    check(tmp_path, LOAD, tests, models=MODELS, crud=CRUD, service="")


PAIRS = """
def pair(session: Session):
    shelf = Shelf(name='a')
    session.add(shelf)
    session.flush()
    return shelf, 'a'
def nested(session: Session, flag=False):
    if flag:
        return 1, pair(session)
    return 1, (pair(session)[0], 'a')
def loose():
    return Shelf(name='a'), 'a'
def either(session: Session, flag):
    return pair(session) if flag else None
def around(session: Session):
    return around(session)[0], 'a'
@pytest.fixture
def make_pair(session, book_factory):
    def _make():
        return book_factory(), 1
    return _make
def test_all(session):
    assert nested(session) and either(session, 1)
"""


@pytest.mark.parametrize(
    "body",
    [
        "new, _ = pair(session)\nsession.expire_all()\nassert new.name  # CV037",
        "new, _ = pair(session)\nsession.expire(new)\nassert new.name  # CV037",
        "_, (new, _) = nested(session)\nsession.expire_all()\nassert new.name  # CV037",
        "new, _ = make_pair()\nsession.expire_all()\nassert new.title  # CV037",
        "new, _ = either(session, 1)\nsession.expire_all()\nassert new.name  # CV037",
        "both = pair(session)\nnew = both[0]\nsession.expire_all()\nassert new.name and both[0].name  # CV037",
        "new = pair(session)[0]\nsession.expire_all()\nassert new.name  # CV037",
        # Got after the expiration, loaded again, what is no object, and what the session does not have or may not have.
        "session.expire_all()\nnew, _ = pair(session)\nassert new.name",
        "new, _ = pair(session)\nsession.expire_all()\nsession.refresh(new)\nassert new.name",
        "_, text = pair(session)\nsession.expire_all()\nassert text.name",
        "new, _ = loose()\nsession.expire_all()\nassert new.name",
        "new, _ = around(session)\nsession.expire_all()\nassert new.name",
    ],
)
def test_an_expired_object_that_is_unpacked_from_what_a_function_gives(tmp_path: Path, body: str) -> None:
    """The function says what it gives at each place, also a function that a fixture gives."""
    used = [name for name in ("session", "make_pair") if name in body]
    tests = f"{IN_TESTS}{PAIRS}def test_one({', '.join(used)}):\n{indent(body, '    ')}\n"
    check(tmp_path, LOAD, tests, models=MODELS, crud=CRUD, service="")


def test_an_expired_object_that_the_setup_of_a_class_keeps(tmp_path: Path) -> None:
    """The entry says how to load it, with the session of the test."""
    tests = (
        "class TestOne:\n    @pytest.fixture(autouse=True)\n    def setup(self, session, book_factory):\n"
        "        self.session, self.book = session, book_factory()\n"
        "    def test_one(self, session):\n        session.expire_all()\n        assert self.book.title  # CV037\n"
    )
    [entry] = check(tmp_path, LOAD, IN_TESTS + tests, models=MODELS, crud=CRUD, service="")
    assert "`self.book.title` is read after `session.expire_all()`" in entry.message
    assert '`await session.refresh(self.book, ["title"])`' in (entry.fix or "")


FORGETS = (
    "from kwik.crud import AutoCRUD, UserCtx\nfrom app.models import Book, Shelf\n"
    "class BooksCRUD(AutoCRUD[UserCtx, Book, BaseModel, BaseModel, int]):\n"
    "    def forget(self, key, context: UserCtx):\n        book = context.session.get(Book, key)\n"
    "        context.session.expire(book)\n        return book\n"
    "    def forget_all(self, key, context: UserCtx):\n        book = context.session.get(Book, key)\n"
    "        context.session.expire_all()\n        return book\n"
    "    def through(self, key, context: UserCtx):\n        return self.forget(key, context)\n"
    "    def of_shelf(self, key, context: UserCtx):\n        shelf = context.session.get(Shelf, key)\n"
    "        context.session.expire(shelf)\n        context.session.refresh(shelf, ['books'])\n"
    "        return shelf.books[0]\nbooks = BooksCRUD()\n"
    "@router.get('/all')\ndef use_all(ctx: UserCtx):\n    books.forget_all(1, ctx)\n    books.through(1, ctx)\n"
    "    books.of_shelf(1, ctx)\n"
)
"""A CRUD class whose methods give objects that they have expired."""


@pytest.mark.parametrize(
    "body",
    [
        "book = books.forget(1, ctx)\nreturn book.title  # CV037",
        "book = books.forget_all(1, ctx)\nreturn book.title  # CV037",
        "book = books.through(1, ctx)\nreturn book.title  # CV037",
        "return books.forget(1, ctx).title  # CV037",
        "book = books.forget(1, ctx)\nmade(book.title)  # CV037\nreturn book.title",
        "book = books.forget(1, ctx)\nctx.session.refresh(book)\nreturn book.title",
        "book = books.forget(1, ctx)\nbook.title = 'x'\nreturn book.title",
        "for key in (1, 2):\n    made(books.forget(key, ctx).title)  # CV037",
    ],
)
@pytest.mark.parametrize("is_same_file", [True, False])
def test_an_object_that_a_method_of_a_crud_class_has_expired(tmp_path: Path, body: str, *, is_same_file: bool) -> None:
    """What reads it names the call that gives it, in its own file, wherever the method expires it."""
    route = f"{GET}def route(ctx: Context):\n{indent(body, '    ')}\n"
    if is_same_file:
        found = check(tmp_path, FORGETS + route, models=MODELS)
    else:
        found = check(tmp_path, f"from app.crud import books\n{route}", models=MODELS, crud=FORGETS)
    source = (tmp_path / "src/app/m.py").read_text().splitlines()
    for entry in found:
        [(call, line)] = re.findall(r"is read after `(books\.[^`]*)` on line (\d+), which may have", entry.message)
        assert call in source[int(line) - 1]
        assert "await ctx.session.refresh(" in (entry.fix or "")


def test_an_object_that_leads_back_to_an_expired_one(tmp_path: Path) -> None:
    """It comes from another file as well, with what removed its values."""
    source = (
        f"from app.crud import books\n{GET}def route(ctx: Context):\n    book = books.of_shelf(1, ctx)\n"
        "    made(book.title)\n    return book.shelf.name  # CV037\n"
    )
    models, pair = MODELS, "    shelf: Mapped[Shelf] = relationship()\n    labels"
    for old, new in (
        ("books: Mapped[list['Book']] = relationship()", BACK.format("books", "shelf", "list['Book']")),
        (pair, f"    {BACK.format('shelf', 'books', 'Shelf')}\n    labels"),
    ):
        assert old in models
        models = models.replace(old, new)
    [entry] = check(tmp_path, source, models=models, crud=FORGETS)
    assert "`book.shelf.name` is read after `books.of_shelf(1, ctx)` on line" in entry.message


BACK = "{0}: Mapped[{2}] = relationship(back_populates='{1}')"


@pytest.mark.parametrize(
    "body",
    [
        "book = books.forget(1, admin_context)\nassert book.title  # CV037",
        "book = books.forget(1, admin_context)\nclient.get('/')\nassert book.title",
        "book = books.forget(1, admin_context)\nadmin_context.session.get(Book, 1)\nassert book.title",
        "assert role.name  # CV037",
        "client.get('/')\nassert role.name",
        "admin_context.session.get(Role, 1)\nassert role.name",
        "assert named.name  # CV037",
    ],
)
def test_an_object_that_another_file_has_expired_for_a_test(tmp_path: Path, body: str) -> None:
    """A method of the application or a fixture did it; a request in between loads the columns again."""
    conftest = (
        "import pytest\npytest_plugins = ('kwik.testing.fixtures',)\n"
        "@pytest.fixture\ndef role(session, role_factory):\n"
        "    role = role_factory(name='a')\n    session.expire(role)\n    return role\n"
        "@pytest.fixture\ndef named(role):\n    return role\n"
    )
    write(tmp_path / "tests/conftest.py", conftest)
    used = [name for name in ("client", "admin_context", "role", "named") if re.search(rf"\b{name}\b", body)]
    tests = f"def test_a({', '.join(used)}):\n{indent(body, '    ')}\n"
    tests = f"from kwik.models import Role\nfrom app.crud import books\nfrom app.models import Book\n{tests}"
    source = f"from app.crud import books\n{GET}def route(ctx: Context):\n    return books.forget(1, ctx).id  # CV037\n"
    *_, entry = check(tmp_path, source, tests, models=MODELS, crud=FORGETS)
    if "role.name  #" in body or "named.name" in body:
        assert "is read after `session.expire(role)` on line 6 of `tests.conftest.role`" in entry.message


def test_relationships_of_what_the_factories_of_kwik_give(tmp_path: Path) -> None:
    """They load some of them, which the API table names; a factory of the project with such a name is another one."""
    tests = (
        "import pytest\npytest_plugins = ('kwik.testing.fixtures',)\n"
        "def test_one(role_factory, user_factory, permission_factory, admin_context):\n"
        "    role = role_factory(name='a')\n    assert role.users == []  # CV045\n"
        "    assert role.permissions == [] and role.user_count == 0\n    assert role.permissions[0].roles  # CV045\n"
        "    user = user_factory()\n    assert user.roles == [] and user.permissions == []\n"
        "    assert user.roles[0].user_count == 1 and user.roles[0].users  # CV045\n"
        "    assert permission_factory(name='a').roles  # CV045\n"
        "    other = role_factory()\n    admin_context.session.refresh(other, ['users'])\n"
        "    assert other.users == []\n"
        "async def test_two(role_factory):\n    role = await role_factory()\n    assert role.users == []  # CV045\n"
        "class TestOwn:\n    @pytest.fixture\n    def role_factory(self): return made\n"
        "    def test_three(self, session, role_factory):\n        session.flush()\n"
        "        assert role_factory().users == []\n"
        "def helper(role_factory): return role_factory().users\n"
    )
    entries = check(tmp_path, LOAD, KWIK_MODELS + tests)
    assert entries[0].fix == 'load it before, by its name: `await admin_context.session.refresh(role, ["users"])`'


def test_the_session_that_loads_what_a_factory_gives(tmp_path: Path) -> None:
    """It is one that the test has, or else the entry says to request it."""
    tests = (
        "pytest_plugins = ('kwik.testing.fixtures',)\n"
        "def test_one(role_factory):\n    assert role_factory().users == []  # CV045\n"
        "def test_two(role_factory, session):\n    assert role_factory().users == []  # CV045\n"
    )
    one, two = check(tmp_path, LOAD, KWIK_MODELS + tests)
    fix = 'load it before, by its name: `await session.refresh(..., ["users"])`'
    assert (one.fix, two.fix) == (f"{fix}, with the fixture `session`", fix)


def test_relationships_of_what_a_fixture_makes_with_a_factory_of_kwik(tmp_path: Path) -> None:
    """The test that requests the fixture reads them."""
    tests = (
        "import pytest\npytest_plugins = ('kwik.testing.fixtures',)\n"
        "@pytest.fixture\ndef role(role_factory): return role_factory(name='a')\n"
        "@pytest.fixture\ndef user(user_factory):\n    made = user_factory()\n    yield made\n"
        "@pytest.fixture\ndef other(role): return role\n"
        "@pytest.fixture\ndef book(session): return session.get(User, 1)\n"
        "def test_one(role):\n    assert role.permissions == []\n    assert role.users == []  # CV045\n"
        "def test_two(user, other):\n    assert user.roles == []\n    assert user.roles[0].users  # CV045\n"
        "    assert other.users == []  # CV045\n"
        "def test_three(book): assert book.roles == []\n"
        "class TestOwn:\n    @pytest.fixture\n    def role(self, session): return made\n"
        "    def test_four(self, role): assert role.users == []\n"
    )
    entry, *_ = check(tmp_path, LOAD, KWIK_MODELS + tests)
    assert f"the object from line {entry.line - 2} does not have it" in entry.message
    assert (entry.fix or "").endswith('`await session.refresh(role, ["users"])`, with the fixture `session`')


def test_relationships_of_kwik_in_kwik_itself(tmp_path: Path) -> None:
    """Its own definitions count there."""
    models = (
        "from sqlalchemy.orm import DeclarativeBase, Mapped, relationship\nclass Base(DeclarativeBase): ...\n"
        "class User(Base):\n    __tablename__ = 'users'\n"
        "    roles: Mapped[list['Role']] = relationship(lazy='selectin')\n"
        "    @property\n    def permissions(self): ...\n"
        "class Role(Base):\n    __tablename__ = 'roles'\n    users: Mapped[list[User]] = relationship()\n"
    )
    write(tmp_path / "src/kwik/models/user.py", models)
    write(tmp_path / "src/kwik/__init__.py", "")
    write(tmp_path / "src/kwik/models/__init__.py", "from .user import Role, User\n")
    source = (
        f"from kwik.models.user import Role, User\n{GET}def route(session: Session, user: User, role: Role):\n"
        "    made(user.roles, user.permissions, role.users)\n    return session.get(User, 1).permissions\n"
    )
    check(tmp_path, source)


def test_messages_on_the_relationships_of_any_object(tmp_path: Path) -> None:
    """The entry says where the object comes from, and has a call that loads what is read."""
    raises = 'which is `lazy="raise"` in 2.0, so the read raises'
    source = (
        f"{OBJECTS}{KWIK_MODELS}{GET}def route(session: Session, ctx: Context, user: User, flag):\n"
        "    one = ctx.user if flag else session.get(User, 1)\n    made(one.roles)  # CV045\n"
        "    made(ctx.user.roles)  # CV045\n    made(user.roles)  # CV038\n"
        "    made(ctx.user.permissions)  # CV045\n    made(user.permissions)  # CV038\n"
        "    session.refresh(ctx.user)\n"
        "    for role in ctx.user.roles:  # CV045\n        made(role.permissions)  # CV045\n"
        "    made(session.get(User, 1).permissions, session.get(Role, 1).user_count)  # CV045 CV045\n"
        "    made(crud_users.get(entity_id=1, context=ctx).permissions)  # CV045\n"
    )
    first = HEADER.count("\n") + source.partition("    made(")[0].count("\n")
    mixed, own, given, all_of_own, all_of_given, _again, nested, column, property_, crud = check(
        tmp_path, source, models=MODELS, crud=CRUD
    )
    context = "kwik loads none of the relationships of the user of a context"
    assert own.message == f"`ctx.user.roles` reads `User.roles`, {raises}: {context}"
    assert own.fix == 'load it before, by its name: `await ctx.session.refresh(ctx.user, ["roles"])`'
    assert (own.severity, own.family) == ("edit", "prepare")
    assert given.message == (
        f"`user.roles` reads `User.roles`, {raises}: it is not certain that the function gets the object with it"
    )
    assert given.fix == 'load it before, by its name: `await session.refresh(user, ["roles"])`'
    assert (given.severity, given.family) == ("review", "prepare")
    assert all_of_own.message == f"`ctx.user.permissions` reads `User.roles`, {raises}: {context}"
    assert all_of_own.fix == ("get them with a query: `await crud_users.get_permissions(user=ctx.user, context=ctx)`")
    assert all_of_given.fix == "get them with a query: `await crud_users.get_permissions(user=user, context=...)`"
    assert nested.fix == 'load it before, by its name: `await ctx.session.refresh(role, ["permissions"])`'
    assert nested.message.endswith(context)
    assert mixed.message.endswith(f"the object from line {first} does not have it")
    assert mixed.fix == 'load it before, by its name: `await session.refresh(one, ["roles"])`'
    load = "load it with the object: {} in the options of the statement or of `get`"
    assert property_.fix == load.format("`selectinload(User.roles).selectinload(Role.permissions)`")
    assert column.message == (
        "`session.get(Role, 1).user_count` reads `Role.user_count`, which is a deferred column, and an async session "
        f"loads none on access: the object from line {first + 9} does not have it"
    )
    assert column.fix == load.format("`undefer(Role.user_count)`")
    assert crud.fix == "get them with a query: `await crud_users.get_permissions(user=..., context=ctx)`"


@pytest.mark.parametrize(
    ("body", "user", "context", "code"),
    [
        ("user = ctx.user", "user", "ctx", "CV045"),
        ("user = self.ctx.user", "user", "self.ctx", "CV045"),
        ("own = Context(session=given, user=given)", "own.user", "own", "CV038"),
        ("made()", "shared.user", "shared", "CV038"),
        ("made()", "self.ctx.user", "self.ctx", "CV045"),
        # A user of something else: the context of the function.
        ("made()", "key.user", "ctx", "CV038"),
        ("made()", "self.user", "ctx", "CV038"),
        ("made()", "user", "ctx", "CV038"),
        ("user = ctx.user if flag else key.user", "user", "ctx", "CV038"),
    ],
)
def test_messages_on_the_user_of_a_context(tmp_path: Path, body: str, user: str, context: str, code: str) -> None:
    """The calls that load what the user has take the context and its session, whatever name the user has."""
    source = (
        f"{KWIK_MODELS}shared = Context(session=made, user=made)\n{SERVICE}"
        f"    async def run(self, ctx: Context, user: User, key: ApiKey, given, flag):\n        {body}\n"
        f"        made({user}.roles)  # {code}\n        made({user}.permissions)  # {code}\n"
        "        ctx.session.expire_all()\n        made(ctx.user.name)  # CV037\n"
    )
    one, every, expired = check(tmp_path, source)
    assert one.fix == f'load it before, by its name: `await {context}.session.refresh({user}, ["roles"])`'
    call = f"crud_users.get_permissions(user={user}, context={context})"
    assert every.fix == f"get them with a query: `await {call}`"
    assert '`await ctx.session.refresh(ctx.user, ["name"])`' in expired.fix


GOT = "user = await crud_users.get(entity_id=1, context={})\nmade(user.roles)  # CV045"
EXPIRED = "user = await {0}.get(User, 1)\n{0}.expire(user)\nmade(user.name)  # CV037"


@pytest.mark.parametrize(
    ("parameters", "body", "session"),
    [
        # The session on which the object was got, or lost its values.
        ("src: Session, dst: Session", EXPIRED.format("dst"), "dst"),
        ("ctx: Context, src: Session", EXPIRED.format("ctx.session"), "ctx.session"),
        (
            "src: Session, dst: Session",
            "user = await dst.scalar(select(aliased(User)))\nmade(user.roles)  # CV045",
            "dst",
        ),
        # That of the context, or the one, which the call gets that gives the object.
        ("ctx: Context", GOT.format("ctx"), "ctx.session"),
        ("ctx: Context, db: Session", GOT.format("ctx"), "ctx.session"),
        ("ctx, db: Session", GOT.format("ctx"), "ctx.session"),
        ("ctx: Context", f"db = create_session(eng)\n{GOT.format('ctx')}", "ctx.session"),
        ("ctx: Context", f"{GOT.format('ctx')}\nwith create_session(eng) as db:\n    made(db)", "ctx.session"),
        ("one: Context, two: Context", GOT.format("two"), "two.session"),
        ("src: Session, dst: Session", "user = find(dst)\nmade(user.roles)  # CV038", "dst"),
        # Of an object from elsewhere, the only one that the function has.
        ("user: User, db: Session", "made(user.roles)  # CV038", "db"),
        ("user: User, ctx: Context", "made(user.roles)  # CV038", "ctx.session"),
        ("user: User, src: Session, dst: Session", "made(user.roles)  # CV038", "session"),
        ("user: User, ctx: Context, db: Session", "made(user.roles)  # CV038", "session"),
        ("db: Session", GOT.format("Context(session=made, user=None)"), "session"),
        ("db: Session, one: Context, flag", GOT.format("one if flag else made"), "session"),
    ],
)
def test_session_in_a_message(tmp_path: Path, parameters: str, body: str, session: str) -> None:
    """The one that has the object, by the name that it has there."""
    find = "def find(session: Session) -> User: ...\n"
    route = f"{GET}async def route({parameters}):\n{indent(body, ' ' * 4)}\n"
    [entry] = check(tmp_path, f"{OBJECTS}{KWIK_MODELS}{find}{route}", models=MODELS, crud=CRUD)
    assert f"`await {session}.refresh(user, [" in entry.fix


@pytest.mark.parametrize(
    ("body", "session"),
    [(GOT.format("self.ctx"), "self.ctx.session"), (EXPIRED.format("self.session"), "self.session")],
)
def test_session_of_an_object_in_a_message(tmp_path: Path, body: str, session: str) -> None:
    """It may be an attribute, also when the function has another one under a name."""
    source = (
        f"{KWIK_MODELS}class Service:\n    def __init__(self, session: Session, ctx: Context):\n"
        "        self.session = session\n        self.ctx = ctx\n"
        f"    async def run(self, db: Session):\n{indent(body, ' ' * 8)}\n"
    )
    [entry] = check(tmp_path, source)
    assert f"`await {session}.refresh(user, [" in entry.fix


def test_session_of_a_function_around_it_in_a_message(tmp_path: Path) -> None:
    """A nested function has the names of the one that it is in."""
    source = (
        f"{KWIK_MODELS}{GET}async def route(db: Session, own: Context):\n    async def inner():\n"
        f"{indent(GOT.format('own'), ' ' * 8)}\n    await inner()\n"
    )
    [entry] = check(tmp_path, source)
    assert "`await own.session.refresh(user, [" in entry.fix


def test_context_in_a_message(tmp_path: Path) -> None:
    """The query for the permissions of a user takes the context whose session has the user, when there is one."""
    source = (
        f"{KWIK_MODELS}{GET}async def route(ctx: Context, db: Session, user: User):\n"
        "    one = await crud_users.get(entity_id=1, context=ctx)\n    made(one.permissions)  # CV045\n"
        "    made(user.permissions)  # CV038\n"
        "class Holder:\n    def __init__(self, session: Session):\n        self.session = session\n"
        "    async def run(self):\n        one = find(self.session)\n        made(one.permissions)  # CV038\n"
        "def find(session: Session) -> User: ...\n"
    )
    contexts = [entry.fix.partition("context=")[2] for entry in check(tmp_path, source)]
    assert contexts == ["ctx)`", "...)`", "...)`"]


def test_messages_on_the_relationships_of_kwik_in_sync_code(tmp_path: Path) -> None:
    """Nothing is awaited there, and the methods of the CRUD classes are coroutines."""
    kept = (
        f"{OBJECTS}{KWIK_MODELS}def main(session: Session, ctx: Context, user: User):  # CV021\n"
        "    made(ctx.user.roles)  # CV045\n    made(user.permissions)  # CV038\n"
        "    made(session.get(User, 1).permissions)  # CV045\n"
    )
    _, own, given, loaded = check(tmp_path, "", kept=kept, models=MODELS, crud=CRUD)
    assert own.fix == 'load it before, by its name: `ctx.session.refresh(ctx.user, ["roles"])`'
    assert given.fix == (
        'load the roles before, and then what each has: `session.refresh(user, ["roles"])`, and for each `role` of '
        '`user.roles` `session.refresh(role, ["permissions"])`'
    )
    assert loaded.fix == (
        "load it with the object: `selectinload(User.roles).selectinload(Role.permissions)` "
        "in the options of the statement or of `get`"
    )


def test_messages_on_the_relationships_of_kwik(tmp_path: Path) -> None:
    """The entry says that the read raises, and how to load what it reads."""
    source = (
        "made(session.get(User, 1).roles)  # CV045\nmade(crud_users.get(entity_id=1, context=ctx).roles)  # CV045\n"
    )
    first = OBJECTS.count("\n") + HEADER.count("\n") + ROUTE.count("\n") + KWIK_MODELS.count("\n") + 1
    loaded, crud = check_body(tmp_path, source, before=KWIK_MODELS)
    assert loaded.message == (
        '`session.get(User, 1).roles` reads `User.roles`, which is `lazy="raise"` in 2.0, so the read raises: '
        f"the object from line {first} does not have it"
    )
    assert loaded.fix == (
        "load it with the object: `selectinload(User.roles)` in the options of the statement or of `get`"
    )
    assert crud.fix == 'load it before, by its name: `await ctx.session.refresh(..., ["roles"])`'
    assert (loaded.severity, loaded.family) == ("edit", "prepare")


# -- attributes that are read after flush() or expire() --------------------------------------------------------


@pytest.mark.parametrize(
    "body",
    [
        # Under another name than the one it is added by.
        (
            "book = Book()\nother = book\nother.title = 'x'\nsession.add(book)\nsession.flush()\n"
            "made(other.changed, other.upper)  # CV037\nsession.flush()\nreturn other.changed"
        ),
        # A new object: an insert gives the values that the database makes back, but for these two kinds.
        (
            "book = Book(title='x', visits=func.random())\nsession.add(book)\nsession.flush()\n"
            "made(book.upper, book.visits)  # CV037 CV037\n"
            "made(book.creation_time, book.added, book.size, book.id, book.title, book.changed, book.marked)\n"
            "made(book.plain, book.LIMIT, book.text(), book.text, book.awaitable_attrs, book.__tablename__)"
        ),
        (
            "book = Book(title='x')\nbook.visits = func.random()\nsession.add_all([book])\nsession.flush()\n"
            "return book.visits  # CV037"
        ),
        (
            "book = session.get(Book, 1)\nbook.visits = func.random()\nsession.flush()\nmade(book.visits)  # CV037\n"
            "book.visits = func.random()\nsession.flush()\nreturn book.visits  # CV037"
        ),
        "book = Book(title='x')\nsession.flush()\nreturn book.upper",
        "book = Book(title='x')\nsession.add(book)\nreturn book.upper",
        "book = Book(title='x')\nsession.add(book)\nmade(book.upper)\nsession.flush()",
        # A changed one: those that it makes on update.
        (
            "book = session.get(Book, 1)\nbook.title = 'x'\nsession.flush()\n"
            "made(book.changed, book.marked)  # CV037 CV037\nmade(book.size, book.upper)  # CV037 CV037\n"
            "made(book.id, book.title, book.creation_time, book.added, book.plain)"
        ),
        "book = session.get(Book, 1)\nsetattr(book, given, 1)\nsession.flush()\nreturn book.changed  # CV037",
        "book = session.get(Book, 1)\nsetattr(book, 'changed', 1)\nsession.flush()\nreturn book.changed",
        "book = session.get(Book, 1)\nbook.visits += 1\nsession.flush()\nreturn book.changed  # CV037",
        "book = session.get(Book, 1)\nsession.flush()\nreturn book.changed",
        "book = Book()\nbook.title = 'x'\nsession.add(book)\nsession.flush()\nreturn book.changed",
        "book = Book(visits=func.random())\nsession.flush()\nreturn book.visits",
        (
            "book = session.get(Book, 1)\nbook.visits = Book.visits + 1\nsession.refresh(book, ['visits'])\n"
            "session.flush()\n"
            "return book.visits"
        ),
        # Paths: what one of them leaves may be so.
        (
            "book = Book() if flag else session.get(Book, 1)\nbook.title = 'x'\nsession.flush()\n"
            "return book.changed  # CV037"
        ),
        (
            "if flag:\n    book = Book()\nelse:\n    book = session.get(Book, 1)\nbook.title = 'x'\nsession.flush()\n"
            "return book.changed  # CV037"
        ),
        (
            "book = session.get(Book, 1)\nif flag:\n    book.title = 'x'\nelse:\n    session.expire(book)\n"
            "session.flush()\nreturn book.visits  # CV037"
        ),
        (
            "book = Book()\nif flag:\n    book.visits = func.random()\nsession.add(book)\nsession.flush()\n"
            "return book.visits  # CV037"
        ),
        "book = session.get(Book, 1)\nsession.add(book)\nsession.flush()\nreturn book.changed, book.upper",
        "book = session.get(Book, 1)\nbook.title = 'x'\nsession.flush()\nbook = given\nreturn book.changed",
        # A value that the statement computes.
        "book = session.get(Book, 1)\nbook.visits = Book.visits + 1\nsession.flush()\nreturn book.visits  # CV037",
        "book = session.get(Book, 1)\nbook.visits = func.random()\nsession.flush()\nreturn book.visits  # CV037",
        "book = session.get(Book, 1)\nbook.visits = Book.LIMIT + 1\nsession.flush()\nreturn book.visits",
        "book = session.get(Book, 1)\nbook.visits = BooksCRUD.LIMIT\nsession.flush()\nreturn book.visits",
        (
            "book = session.get(Book, 1)\nbook.visits = Book.visits + 1\nbook.visits = 1\nsession.flush()\n"
            "return book.visits"
        ),
        # What loads the values again.
        "book = Book()\nsession.add(book)\nsession.flush()\nsession.refresh(book)\nreturn book.upper",
        (
            "book = session.get(Book, 1)\nbook.title = 'x'\nsession.flush()\nsession.refresh(book, ['changed'])\n"
            "return book.changed, book.size  # CV037"
        ),
        "book = session.get(Book, 1)\nbook.changed = 'x'\nsession.flush()\nreturn book.changed, book.marked  # CV037",
        # An object whose class is not known: the names that some model has with such a value.
        "session.add(given)\nsession.flush()\nreturn given.name, given.id, given.changed, given.upper  # CV037",
        "given.name = 'x'\nsession.flush()\nreturn given.name, given.other, given.changed  # CV037",
        "data = made()\ndata.name = 'x'\nsession.flush()\nreturn data.other, data.size  # CV037",
        "session.flush()\nreturn given.changed",
        # An object of a class that is none of a model.
        "ctx.name = 'x'\nsession.flush()\nreturn ctx.changed",
        # Another function that flushes, or another session.
        "book = Book()\nsession.add(book)\nmade.flush()\nreturn book.upper",
    ],
)
def test_attribute_read_after_flush(tmp_path: Path, body: str) -> None:
    """After a flush, only what the database made of an object that the function added or changed is reported."""
    check_body(tmp_path, body, before="from sqlalchemy import func\nfrom app.crud import BooksCRUD\n")


@pytest.mark.parametrize(
    "body",
    [
        (
            "book = session.get(Book, 1)\nsession.expire(book)\n"
            "made(book.title, book.labels, book.id)  # CV037 CV037 CV037\n"
            "made(book.text(), book.LIMIT, Book.title, book.awaitable_attrs, book.__tablename__)"
        ),
        "session.expire(given)\nreturn given.name, given.id  # CV037 CV037",
        "book = session.get(Book, 1)\nsession.expire(book, ['title'])\nreturn book.title, book.visits  # CV037",
        (
            "book = session.get(Book, 1)\nsession.expire(book, attribute_names=['title', 'visits'])\n"
            "return book.title, book.visits  # CV037 CV037"
        ),
        "book = session.get(Book, 1)\nsession.expire(book, given)\nreturn book.title  # CV037",
        "book = session.get(Book, 1)\nsession.expire_all()\nreturn book.title  # CV037",
        "found = session.scalars(select(Book)).all()\nsession.expire_all()\nreturn [b.title for b in found]  # CV037",
        "found = session.scalars(select(Book)).all()\nsession.expire_all()\nreturn found[0].LIMIT, found[0].text",
        "session.expire_all()\nreturn given.name, ctx.user",
        "found = session.scalars(select(Book)).all()\nsession.expire(found[0])\nreturn found[0].title",
        "book = session.get(Book, 1)\nsession.expire(book)\nfound = [book, given]\nreturn found[0].title  # CV037",
        "book = Book()\nsession.expire_all()\nreturn book.title",
        "book = Book()\nsession.add(book)\nsession.flush()\nsession.expire_all()\nreturn book.title  # CV037",
        # What a relationship gives is loaded with it, once it is there again.
        *(
            (
                "shelf = session.get(Shelf, 1, options=[selectinload(Shelf.books)])\n"
                f"{expire}\nreturn [book.title for book in shelf.books]{code}"
            )
            for expire, code in (
                ("session.expire(shelf)", "  # CV037"),
                ("session.expire_all()", "  # CV037"),
                ("session.expire_all()\nsession.refresh(shelf, ['books'])", ""),
            )
        ),
        (
            "book = session.get(Book, 1, options=[selectinload(Book.shelf)])\nshelf = book.shelf\n"
            "session.expire_all()\nreturn shelf.name  # CV037"
        ),
        # What brings the values back.
        "book = session.get(Book, 1)\nsession.expire(book)\nsession.refresh(book)\nreturn book.title",
        (
            "book = session.get(Book, 1)\nsession.expire(book)\nsession.refresh(book, ['title'])\n"
            "return book.title, book.visits  # CV037"
        ),
        "book = session.get(Book, 1)\nsession.expire(book)\nsession.refresh(book, given)\nreturn book.title",
        "book = session.get(Book, 1)\nsession.expire(book)\nbook.title = 'x'\nreturn book.title",
        "book = session.get(Book, 1)\nsession.expire(book)\nbook = session.get(Book, 1)\nreturn book.title",
        "book = session.get(Book, 1)\nsession.expire(book)\nsession.run_sync(lambda _: book.title)",
        (
            "book = session.get(Book, 1)\nsession.expire(book)\nbook.title = 'x'\nsession.flush()\n"
            "return book.visits, book.changed  # CV037"
        ),
        (
            "book = session.get(Book, 1)\nbook.title = 'x'\nsession.expire(book)\nsession.flush()\n"
            "return book.visits  # CV037"
        ),
        (
            "book = session.get(Book, 1)\nbook.visits = Book.visits + 1\nsession.refresh(book)\nsession.flush()\n"
            "return book.visits, book.changed"
        ),
        # Paths.
        "book = session.get(Book, 1)\nif flag:\n    session.expire(book)\nreturn book.title  # CV037",
        "book = session.get(Book, 1)\nif flag:\n    session.expire(book)\n    return None\nreturn book.title",
        "book = session.get(Book, 1)\nwhile flag:\n    made(book.title)  # CV037\n    session.expire(book)",
        (
            "book = session.get(Book, 1)\nsession.expire(book)\nif flag:\n    session.refresh(book)\n"
            "return book.title  # CV037"
        ),
    ],
)
def test_attribute_read_after_expire(tmp_path: Path, body: str) -> None:
    """After an expiration, every attribute that it may concern is reported, until something loads it."""
    check_body(tmp_path, body)


BOOK_ADDED = "book = Book(title='x')\nsession.add(book)\n"
KEEPS = (
    "for title in given:\n    book = Book(title=title)\n    session.add(book)\n    try:\n"
    "        session.commit()\n        {}\n    except ValueError:\n        session.rollback()"
)
FAILS = "try:\n    session.flush()\nexcept ValueError:\n    session.rollback()"
IMPORTS = (
    "for title in given:\n    try:\n        session.add(Book(title=title, shelf_id=shelf.id)){}\n"
    "        session.commit()\n    except ValueError:\n        session.rollback()"
)


@pytest.mark.parametrize(
    "body",
    [
        f"{BOOK}session.rollback()\nmade(book.id, book.shelf, book.text(), book.LIMIT)  # CV037 CV037",
        f"{FOUND}session.rollback()\nreturn [b.title for b in found]  # CV037",
        f"{BOOK}session.rollback()\nreturn {WHOLE}  # CV037",
        "made(ctx.user.email)\nctx.session.rollback()\nreturn ctx.user.email  # CV037",
        # The code goes on after an error.
        f"{BOOK}{FAILS}\nreturn book.title  # CV037",
        f"shelf = session.get(Shelf, 1)\n{IMPORTS.format('  # CV037')}",
        (
            "for book in session.scalars(select(Book)).all():\n    try:\n        made(book.title)  # CV037\n"
            "        session.commit()\n    except ValueError:\n        session.rollback()"
        ),
        # What the function has added is written for good by then, in a transaction before this one.
        f"shelf = Shelf(name='x')\nsession.add(shelf)\nsession.commit()\n{IMPORTS.format('  # CV037')}",
        f"{BOOK_ADDED}session.commit()\nsession.get(Shelf, 1)\nsession.rollback()\nreturn book.title  # CV037",
        f"{BOOK_ADDED}session.flush()\nsession.commit()\nmade(ctx)\nsession.rollback()\nreturn book.title  # CV037",
        # So is what a loop has made and kept, once a later row fails.
        f"done = []\n{KEEPS.format('done.append(book)')}\nreturn [b.title for b in done]  # CV037",
        f"last = None\n{KEEPS.format('last = book')}\nreturn last and last.title  # CV037",
        f"done = []\n{KEEPS.format('session.refresh(book); done.append(book)')}\nreturn done[0].title  # CV037",
        f"last = None\n{KEEPS.format('pass')}\n        return last.title  # CV037\n    last = book",
        (
            "done = []\nfor title in given:\n    book = Book(title=title)\n    session.add(book)\n    try:\n"
            "        session.flush()\n        session.refresh(book)\n        session.commit()\n"
            "    except ValueError:\n        session.rollback()\n    done.append(book)\nreturn done[0].title  # CV037"
        ),
        (
            "found = [Book(title=title) for title in given]\nsession.add_all(found)\nsession.commit()\n"
            "session.get(Shelf, 1)\nsession.rollback()\nreturn [b.title for b in found]  # CV037"
        ),
        # Otherwise it leaves the session, with its values, and loads nothing.
        *(
            f"lost = []\n{KEEPS.format('pass')}\n        lost.append(book)\n    {then}\nreturn [b.title for b in lost]"
            for then in ("pass", "last = book")
        ),
        f"last = None\n{KEEPS.format('pass')}\n        return book.title\n    last = book\nreturn last.title",
        f"done = []\n{KEEPS.format('done.append(book.id)')}\nreturn done",
        (
            f"done = []\n{KEEPS.format('done.append(book)')}\n"
            "for one in done:\n    session.refresh(one)\nreturn done[0].title"
        ),
        f"{BOOK_ADDED}session.flush()\nsession.rollback()\nreturn book.title, book.labels",
        f"{BOOK_ADDED}session.rollback()\nreturn book.title",
        f"{BOOK_ADDED}{FAILS}\nreturn book.title",
        f"{BOOK_ADDED}try:\n    session.commit()\nexcept ValueError:\n    session.rollback()\nreturn book.title",
        f"{BOOK_ADDED}found = [book]\nsession.flush()\nsession.rollback()\nreturn found[0].title",
        "book = books.create(obj_in=1, context=ctx)\nctx.session.rollback()\nreturn book.title",
        *(
            f"{BOOK_ADDED}try:\n    session.commit()\n    {then}\nexcept ValueError:\n    session.rollback()\n"
            f"    return book.title\nreturn 1"
            for then in (
                "session.refresh(book)",
                "session.refresh(book, ['shelf'])",
                "log(given)",
                "log.info(book.title)",
            )
        ),
        f"{BOOK_ADDED}session.flush()\nsession.refresh(book)\nsession.rollback()\nreturn book.title",
        (
            "for title in given:\n    book = Book(title=title)\n    session.add(book)\n    try:\n"
            "        session.commit()\n    except ValueError:\n        session.rollback()\n        made(book.title)"
        ),
        # No transaction runs, or only a savepoint ends.
        f"{BOOK}session.commit()\nsession.rollback()\nreturn book.title",
        f"{BOOK}session.rollback()\nsession.refresh(book)\nsession.commit()\nsession.rollback()\nreturn book.title",
        f"{BOOK_ADDED}session.commit()\nsession.rollback()\nreturn book.title",
        f"{BOOK}nested = session.begin_nested()\nnested.rollback()\nreturn book.title",
        # Nothing reads it, or it is loaded again.
        f"{BOOK}made(book.title)\nsession.rollback()",
        f"{BOOK}{FAILS}\n    raise\nreturn book.title",
        f"{BOOK}{FAILS}\n    return None\nreturn book.title",
        f"{BOOK}session.rollback()\n{BOOK}return book.title",
        f"{BOOK}session.rollback()\nsession.refresh(book)\nreturn book.title",
        f"{BOOK}session.rollback()\nbook.title = 'x'\nreturn book.title",
        "session.rollback()\nreturn session.get(Book, 1).title",
        f"{BOOK}given.rollback()\nreturn book.title",
    ],
)
def test_attribute_read_after_rollback(tmp_path: Path, body: str) -> None:
    """It removes the values of all objects that were in the database before the transaction."""
    out = f"{OUT}from app.models import Book, Shelf\n"
    check_body(tmp_path, body, before=out)


COMMITS = """
def save(session: Session, one):
    session.add(one)
    session.commit()
    {}
    return one
class Repo:
    def __init__(self, session: Session):
        self.session = session
    def add(self, book: Book) -> Book:
        return save(self.session, book)
"""
LATER = "session.add(Book())\ntry:\n    session.commit()\nexcept ValueError:\n    session.rollback()\n"
SAVES = "for title in given:\n    try:\n        {}\n    except ValueError:\n        session.rollback()"


@pytest.mark.parametrize("then", ["pass", "session.refresh(one)"])
@pytest.mark.parametrize(
    "body",
    [
        f"book = save(session, Book(title='x'))\n{LATER}return book.title  # CV037",
        f"book = Repo(session).add(Book(title='x'))\n{LATER}return book.title  # CV037",
        f"book = Book(title='x')\nsave(session, book)\n{LATER}return book.title  # CV037",
        f"done = []\n{SAVES.format('done.append(save(session, Book()))')}\nreturn [b.title for b in done]  # CV037",
        f"last = None\n{SAVES.format('last = save(session, Book())')}\nreturn last and last.title  # CV037",
        # What fails in the helper is not written, and leaves the session with its values.
        *(
            f"book = Book()\ntry:\n    {save}\nexcept ValueError:\n    session.rollback()\n    return book.title"
            for save in ("save(session, book)", "book = save(session, book)", "Repo(session).add(book)")
        ),
        (
            "for title in given:\n    book = Book(title=title)\n    try:\n        save(session, book)\n"
            "    except ValueError:\n        session.rollback()\n        made(book.title)"
        ),
    ],
)
def test_what_a_helper_commits_and_a_rollback_after_it(tmp_path: Path, body: str, then: str) -> None:
    """The next transaction does not undo it, so it is expired like everything else in the session."""
    check_body(tmp_path, body, before=f"from app.models import Book, Shelf\n{COMMITS.format(then)}")


COUNTING = (
    "for title in given:\n    self.session.add(Book(title=title))\n    try:\n        self.session.commit()\n"
    "        {}\n    except ValueError:\n        self.session.rollback()\n        {}"
)


@pytest.mark.parametrize(
    "body",
    [
        f"{COUNTING.format('self.created += 1', 'self.errors.append(title)')}\nreturn self.created",
        f"{COUNTING.format('self.last = title', 'self.last = None; self.errors.append(title)')}\nreturn self.last",
        "self.created += 1\nself.session.expire_all()\nself.created += 1",
        f"stats = Stats()\n{COUNTING.format('stats.created += 1', 'stats.errors.append(title)')}\nreturn stats",
        f"book = self.session.get(Book, 1)\n{COUNTING.format('self.created += 1', 'made(book.title)  # CV037')}",
        f"item = self.session.get(vendor.Item, 1)\n{COUNTING.format('item.size = 1', 'made(item.name)  # CV037')}",
    ],
)
def test_the_attributes_of_a_service_after_a_rollback(tmp_path: Path, body: str) -> None:
    """Only an object of a model expires, and what a query gives is one, whatever class it has."""
    source = (
        "import vendor\nfrom app.models import Book, Shelf\nclass Stats:\n    def __init__(self):\n"
        "        self.created, self.errors = 0, []\nclass Importer:\n    def __init__(self, session: Session):\n"
        "        self.session, self.created, self.errors, self.last = session, 0, [], None\n"
        f"    def run(self, given):\n{indent(body, '        ')}\n"
    )
    check_body(tmp_path, "return Importer(session).run(given)", before=source)


def test_message_on_an_attribute_read_after_rollback(tmp_path: Path) -> None:
    """It is the one of an expiration, with the line of the rollback."""
    [entry] = check_body(tmp_path, f"{BOOK}session.rollback()\nreturn book.title  # CV037")
    assert entry.message == (
        f"`book.title` is read after `session.rollback()` on line {entry.line - 1}, which may have removed its value: "
        "an async session cannot load it on access"
    )
    assert entry.fix == (
        'load it again before it is read, as with `await session.refresh(book, ["title"])`, or keep the value in a '
        "variable from before"
    )


def test_a_rollback_in_a_test(tmp_path: Path) -> None:
    """The objects of the fixtures were made in the transaction of the test, so they keep their values."""
    tests = (
        "from app.models import Book\n"
        "def test_one(session, admin_user: User, regular_user, user_factory):\n    user = user_factory()\n"
        "    session.rollback()\n    assert admin_user.id and regular_user.id and user.id\n"
        "def test_two(session, user_factory):\n    user = user_factory()\n    session.commit()\n"
        "    session.get(Book, 1)\n    session.rollback()\n    assert user.id  # CV037\n"
        "def test_three(session):\n    book = session.get(Book, 1)\n    session.rollback()\n"
        "    assert book.title  # CV037\n"
    )
    check(tmp_path, LOAD, KWIK_MODELS + tests, models=MODELS)


# -- statements whose rows the server keeps ---------------------------------------------------------------------

STREAMED = "select(Book).execution_options(yield_per=9)"
IN_CALL = "execution_options={'stream_results': True}"
STATEMENTS = (
    f"CHUNKS = {{'yield_per': 9}}\nWHOLE = {{'populate_existing': True}}\nEVERY = {STREAMED}\n"
    f"def titled(title):\n    return {STREAMED}.where(Book.title == title)\n"
    "class Titles:\n    wanted = EVERY.limit(3)\n    def __init__(self, session: Session):\n"
    "        self.session = session\n    def read(self):\n"
    "        return self.session.scalars(self.wanted).all()  # CV025\n"
    f"{GET}def titles(session: Session):\n    return Titles(session).read()\nshop = create_engine(1)\n"
)


@pytest.mark.parametrize(
    "body",
    [
        f"return [book.title for book in session.scalars({STREAMED})]  # CV025",
        f"for book, in session.execute({STREAMED}):  # CV025\n    made(book)",
        f"return session.scalars({STREAMED}.where(Book.id > 1).limit(5)).all()  # CV025",
        "return session.scalars(select(Book).execution_options(stream_results=True)).all()  # CV025",
        "return session.scalars(select(Book).execution_options(**CHUNKS)).all()  # CV025",
        f"return session.execute(select(Book.title), {IN_CALL}).all()  # CV025",
        "return session.execute(select(Book.title), execution_options=dict(yield_per=given)).all()  # CV025",
        "return session.execute(text('x'), execution_options=CHUNKS).all()  # CV025",
        "return ctx.session.scalars(given.execution_options(yield_per=9)).all()  # CV025",
        "return session.scalars(insert(Book).returning(Book).execution_options(yield_per=9)).all()  # CV025",
        # The statement comes from somewhere else.
        f"wanted = {STREAMED}\nreturn session.scalars(wanted.order_by(Book.id)).all()  # CV025",
        (
            "wanted = select(Book)\nif flag:\n    wanted = wanted.execution_options(yield_per=9)\n"
            "session.scalars(wanted)  # CV025"
        ),
        "return session.scalars(titled('x')).all(), session.scalars(EVERY).all()  # CV025 CV025",
        # The connection has the option.
        f"conn = session.connection({IN_CALL})\nmade(conn.execute(given), conn.scalar(given))  # CV025 CV025",
        "conn = session.connection().execution_options(stream_results=True)\nmade(conn.scalars(given))  # CV025",
        "session.connection().execution_options(yield_per=9).execute(given)  # CV025",
        f"session.connection().scalar({STREAMED})  # CV025",
        f"session.connection({IN_CALL})\nmade(session.scalars(select(Book)))  # CV025",
        "with shop.connect().execution_options(yield_per=9) as conn:\n    made(conn.execute(given))  # CV025",
        "with shop.connect() as conn:\n    conn.execution_options(yield_per=9).execute(given)  # CV025",
        # What works with an async session.
        f"return session.scalar({STREAMED})",
        f"return session.get(Book, 1, {IN_CALL})",
        "made(session.scalars(select(Book)).yield_per(9), session.execute(given).yield_per(9))",
        "made(session.scalars(select(Book).execution_options(yield_per=None, stream_results=False)))",
        f"made(session.scalars({STREAMED}.execution_options(yield_per=None)))",
        f"made(session.scalars({STREAMED}, execution_options={{'yield_per': None}}))",
        "made(session.scalars(select(Book).execution_options(**WHOLE)))",
        "made(session.scalars(given, execution_options=WHOLE))",
        f"made(session.run_sync(lambda sync: sync.scalars({STREAMED}).all()))",
        f"made(session.scalars(select({STREAMED}.subquery())))",
        # Another statement by then, or one that gets the option only later.
        f"wanted = {STREAMED}\nwanted = select(Book)\nmade(session.scalars(wanted))",
        "wanted = select(Book)\nmade(session.scalars(wanted))\nwanted = wanted.execution_options(yield_per=9)",
        f"session.connection({IN_CALL})\nsession.commit()\nmade(session.scalars(select(Book)))",
        f"session.connection({IN_CALL})\nsession = given\nmade(session.scalars(select(Book)))",
        # Somebody else's method of that name.
        "given.execution_options(yield_per=9).execute(stmt)",
    ],
)
def test_a_statement_whose_rows_the_server_keeps(tmp_path: Path, body: str) -> None:
    """An async session reads them with other methods, and raises where it runs the statement with these."""
    check_body(tmp_path, body, before=STATEMENTS)


def test_a_statement_with_the_options_of_a_caller(tmp_path: Path) -> None:
    """The entry is where it runs, when one of the callers has the server keep the rows."""
    source = (
        "def rows(session: Session, wanted):\n    return session.scalars(wanted.limit(3)).all()  # CV025\n"
        "def plain(session: Session, wanted):\n    return session.scalars(wanted).all()\n"
        "def off(session: Session, wanted):\n    return session.scalars(wanted).all()\n"
        f"{GET}def route(session: Session):\n    wanted = {STREAMED}.order_by(Book.id)\n    rows(session, wanted)\n"
        "    rows(session, select(Book))\n    plain(session, select(Book))\n"
        "    off(session, wanted.execution_options(yield_per=None))\n"
    )
    check(tmp_path, f"{OBJECTS}{source}", models=MODELS, crud=CRUD)


def test_a_statement_that_is_streamed_already(tmp_path: Path) -> None:
    """That is what the entry says to do."""
    body = (
        f"async for book in await session.stream_scalars({STREAMED}):\n    made(book)\n"
        f"conn = await session.connection({IN_CALL})\nasync for row in await conn.stream(stmt):\n    made(row)\n"
        f"made((await session.stream({STREAMED})).scalars())\n"
    )
    route = f"from kwik.dependencies import Session\n{ROUTE.replace('def route', 'async def route')}"
    source = f"{OBJECTS}{route}{indent(body, '    ').strip()}\n"
    check(tmp_path, source, models=MODELS, crud=CRUD)


def test_messages_on_a_statement_whose_rows_the_server_keeps(tmp_path: Path) -> None:
    """The entry names the method that takes the place of the one that raises."""
    body = f"made(session.scalars({STREAMED}))  # CV025\nmade(session.connection().scalar({STREAMED}))  # CV025"
    streamed, one = check_body(tmp_path, body)
    assert (streamed.severity, streamed.family) == ("edit", "conversion")
    assert streamed.message == (
        "`session.scalars` runs a statement with `yield_per`, for which the server keeps the rows: an `AsyncSession` "
        "raises there"
    )
    assert streamed.fix == (
        "use `stream_scalars` in the place of `scalars`, and read what it gives with `async for`; or leave `yield_per` "
        "out"
    )
    assert one.message.endswith("for which the server keeps the rows: an `AsyncConnection` raises there")
    assert one.fix == "leave `yield_per` out"


@pytest.mark.parametrize(
    "body",
    [
        "session.expire(given, ['shelf'])  # CV037",
        "session.expire(given, attribute_names=['title', 'shelf', 'labels'])  # CV037",
        "book = session.get(Book, 1)\nsession.expire(book, ['shelf'])  # CV037\nreturn book",
        "if flag:\n    session.expire(given, ['labels'])  # CV037",
        # The read has it.
        "book = session.get(Book, 1)\nsession.expire(book, ['labels'])\nreturn book.labels  # CV037",
        # No relationship, not known which, or there again.
        "session.expire(given, ['title'])",
        "session.expire(given)",
        "session.expire(given, stmt)",
        "session.expire(stmt, ['shelf'])",
        "session.expire(given, ['shelf'])\nsession.refresh(given, ['shelf', 'title'])",
        "session.expire(given, ['shelf'])\nsession.refresh(given)",
        "session.expire(given, ['shelf'])\ngiven.shelf = stmt",
        # A new statement loads it again, where its options or the model do.
        (
            "session.expire(given, ['shelf'])\n"
            "return session.scalar(select(Book).where(Book.id == 1).options(selectinload(Book.shelf)))"
        ),
        "session.expire(given, ['shelf'])\ngiven = session.get(Book, 1, options=[joinedload(Book.shelf)])",
        "session.expire(given, ['labels'])\nreturn session.scalars(select(Book)).one()",
        "session.expire(given, ['labels'])\nsession.get(Book, given.id)",
        "session.expire(given, ['labels'])\ngiven = session.get(Book, 1)",
        # Another object of the class.
        "session.expire(given, ['labels'])  # CV037\nsession.get(Book, 2)",
        "session.expire(given, ['labels'])  # CV037\nother = session.get(Book, 2)\nmade(other)",
        "session.expire(given, ['shelf'])  # CV037\nreturn session.scalar(select(Book))",
        "session.expire(given, ['shelf'])  # CV037\nreturn session.scalar(select(Shelf))",
        (
            "book = session.scalar(select(Book).options(selectinload(Book.shelf)))\n"
            "session.expire(book, ['shelf'])  # CV037\nreturn book"
        ),
        # Another one is, or it was before.
        "session.expire(given, ['shelf'])  # CV037\nsession.refresh(given, ['labels'])\nsession.refresh(stmt)",
        "session.refresh(given, ['shelf'])\nsession.expire(given, ['shelf'])  # CV037",
    ],
)
def test_relationship_that_a_function_expires_for_others(tmp_path: Path, body: str) -> None:
    """Who reads it later cannot load it: the entry stands where it is expired, unless this function has a read."""
    source = f"{OBJECTS}{ROUTE.replace('given', 'given: Book')}{indent(body, '    ').strip()}\n"
    check(tmp_path, source, models=MODELS, crud=CRUD)


def test_message_on_a_relationship_that_a_function_expires(tmp_path: Path) -> None:
    """It says what to do in the place of it."""
    source = "def forget(session: Session, book: Book):\n    session.expire(book, ['shelf', 'other'])  # CV037\n"
    route = f"{GET}def route(session: Session, book: Book):\n    forget(session, book)\n    session.flush()\n"
    [entry] = check(tmp_path, f"{OBJECTS}{source}{route}", models=MODELS, crud=CRUD)
    assert entry.message == (
        "`session.expire(book, ['shelf', 'other'])` removes `Book.shelf` and `Book.other`, and nothing here loads that "
        "again: an async session cannot load it where it is read later"
    )
    assert entry.fix == "load it again here, with `await session.refresh(book, ['shelf', 'other'])` in its place"


@pytest.mark.parametrize(
    "body",
    [
        "book = session.get(Book, 1)\nif hasattr(book, given):  # CV038\n    setattr(book, given, 1)",
        "book = session.get(Book, 1)\nreturn {name: getattr(book, name) for name in given}  # CV038",
        "book = session.get(Book, 1)\nreturn [name for name in given if getattr(book, name, None)]  # CV038",
        "return hasattr(ctx.user, given)  # CV038",
        "return hasattr(session.get(User, 1), given)  # CV038",
        # The same is said once of an object.
        "book = session.get(Book, 1)\nif hasattr(book, given):  # CV038\n    return getattr(book, given)",
        # The name is written out, everything is there, or nothing is known of the object.
        "book = session.get(Book, 1)\nreturn hasattr(book, 'title')",
        "book = session.get(Book, 1)\nreturn hasattr(type(book), given), hasattr(Book, given)",
        (
            "book = session.get(Book, 1, options=[selectinload(Book.shelf), selectinload(Book.other)])\n"
            "return hasattr(book, given)"
        ),
        "return hasattr(session.scalar(stmt), given), hasattr(given, stmt)",
        "book = Book(title='x')\nreturn hasattr(book, given)",
        "return getattr(session.get(Node, 1), 'key'), hasattr(session, given)",
        "book = session.get(Book, 1)\nreturn {one.name: getattr(book, one.name) for one in Book.__table__.columns}",
        # The names are in sight, and none is that of a relationship.
        "book = session.get(Book, 1)\nreturn {name: getattr(book, name) for name in ('id', 'title')}",
        "book = session.get(Book, 1)\nfor name in ['id', 'title']:\n    getattr(book, name)",
        "book = session.get(Book, 1)\nreturn [getattr(book, name) for name in FIELDS]",
        "book = session.get(Book, 1)\nown = ('id', 'title')\nreturn [getattr(book, name) for name in own]",
        "book = session.get(Book, 1)\nname = 'title'\nreturn getattr(book, name)",
        "book = session.get(Book, 1)\nreturn [getattr(book, name) for name in Book.__table__.columns.keys()]",
        "book = session.get(Book, 1)\nreturn [getattr(book, name) for name in sorted(Book.__table__.c.keys())]",
        # One of them is, or they are the names of something else after that.
        "book = session.get(Book, 1)\nreturn [getattr(book, name) for name in ('id', 'shelf')]  # CV038",
        (
            "book = session.get(Book, 1)\nmade([getattr(book, given) for given in ('id', 'title')])\n"
            "return getattr(book, given)  # CV038"
        ),
        "book = session.get(Book, 1)\nfor name in ('id',):\n    name = given\n    getattr(book, name)  # CV038",
        "book = session.get(Book, 1)\nreturn [getattr(book, name) for name in ('id', given)]  # CV038",
        # Filled by the function.
        "book = session.get(Book, 1)\nown = []\nown.append('shelf')\nreturn [getattr(book, n) for n in own]  # CV038",
        "book = session.get(Book, 1)\nown = {'id'}\nown.add(given)\nreturn [getattr(book, n) for n in own]  # CV038",
        "book = session.get(Book, 1)\nown = []\nmade(own.count)\nreturn [getattr(book, n) for n in own]",
    ],
)
def test_attribute_whose_name_is_not_written_out(tmp_path: Path, body: str) -> None:
    """It may be a relationship that is not loaded, for which ``hasattr`` raises as well."""
    check_body(tmp_path, body, before=f"{KWIK_MODELS}FIELDS = ('id', 'title')\n")


def test_message_on_an_attribute_whose_name_is_not_written_out(tmp_path: Path) -> None:
    """It names what may be read, and says to ask the class."""
    [entry] = check_body(tmp_path, "book = session.get(Book, 1)\nif hasattr(book, given): ...  # CV038\n")
    assert (entry.code, entry.severity) == ("CV038", "review")
    assert entry.message == (
        "`hasattr(book, given)` raises when the name is that of a relationship or deferred column which is not loaded: "
        "`Book.other` and `Book.shelf`"
    )
    assert entry.fix == "ask the class, `hasattr(type(book), given)`, and load what is read"


# -- the definitions of models ---------------------------------------------------------------------------------

ITEM = (
    "import vendor\nfrom typing import Annotated\nfrom kwik.models import Base, Permission, RecordInfoMixin, User\n"
    "from sqlalchemy import Column, Computed, FetchedValue, Identity, Integer, Sequence, func, text\n"
    "from sqlalchemy.orm import DeclarativeBase, Mapped, declarative_base, declared_attr, mapped_column, relationship\n"
    "from sqlalchemy.orm import column_property\n"
)
ADDED = "session.add(item)\nsession.flush()\n"
CHANGED = "item.title = 'x'\nsession.flush()\n"


@pytest.mark.parametrize(
    ("models", "body"),
    [
        # Where the database makes a value on update.
        *(
            (f"class Item(Base):\n    at{at}\n", f"{CHANGED}return item.at{code}")
            for at, code in (
                (" = Column(Integer, onupdate=text('1'))", "  # CV037"),
                (" = Column(Integer, Computed('1'))", "  # CV037"),
                (": Mapped[int] = mapped_column(server_onupdate=FetchedValue())", "  # CV037"),
                (": Mapped[int] = mapped_column(server_onupdate=None)", ""),
                (": Mapped[int] = mapped_column(onupdate=made)", ""),
                (" = Column(Integer, FetchedValue(), server_default=text('1'))", ""),
                (": Mapped[int] = mapped_column(Identity())", ""),
                (": Mapped[int] = mapped_column(insert_default=Sequence('x'))", ""),
            )
        ),
        (
            ("Stamp = Annotated[str, mapped_column(onupdate=func.now())]\nclass Item(Base):\n    at: Mapped[Stamp]\n"),
            f"{CHANGED}return item.at  # CV037",
        ),
        (
            (
                "class Mixin:\n    @declared_attr\n    def at(cls) -> Mapped[str]:\n"
                "        return mapped_column(onupdate=func.now())\nclass Item(Mixin, Base): ...\n"
            ),
            f"{CHANGED}return item.at  # CV037",
        ),
        # An insert gives such a value back, and nothing is said of a mapper that has it do otherwise.
        *(
            (
                f"class Item(RecordInfoMixin, Base):\n{arguments}    at: Mapped[int] = mapped_column(Computed('1'))\n",
                body,
            )
            for arguments in ("", "    __mapper_args__ = {'confirm_deleted_rows': True, 'eager_defaults': False}\n")
            for body in (
                f"{ADDED}return item.last_modification_time, item.creator_user_id, item.creation_time, item.at",
                f"{CHANGED}return item.at, item.creation_time  # CV037",
            )
        ),
        # Every value is read back, but that of a query in the mapping.
        (
            (
                "class Item(Base):\n    __mapper_args__ = {'eager_defaults': True}\n    title: Mapped[str]\n"
                "    at = Column(Integer, onupdate=text('1'))\n    upper = column_property(func.upper(title))\n"
            ),
            "item.title = 'x'\nsession.flush()\nreturn item.at, item.upper  # CV037",
        ),
        # A name of another model counts where a base is not known, and where nothing in the class has it.
        *(
            (
                (
                    "class Other(Base):\n    at = Column(Integer, onupdate=text('1'))\n"
                    f"class Item({base}):\n    own: Mapped[int]\n{at}"
                ),
                f"item.own = 1\nsession.flush()\nreturn item.own, item.at{code}",
            )
            for base, at, code in (
                ("vendor.Mixin, Base", "", "  # CV037"),
                ("vendor.Mixin, Base", "    at: Mapped[int]\n", ""),
                ("Base", "", ""),
            )
        ),
        ("Own = declarative_base()\nclass Item(Own):\n    size: Mapped[int]\n", f"{ADDED}return item.extra"),
        # What makes a class a model.
        *(
            (f"{base}class Item(Own):\n    size: Mapped[int]\n", "session.expire_all()\nreturn item.size  # CV037")
            for base in ("class Own(DeclarativeBase): ...\n", "Own = declarative_base()\n", "Own = vendor.Base\n")
        ),
        *(
            (f"{base}class Item(vendor.Mixin, Own): ...\n", f"session.expire_all()\nreturn item.size{code}")
            for base, code in (
                ("class Own(DeclarativeBase): ...\n", "  # CV037"),
                ("Own = declarative_base()\n", "  # CV037"),
                ("class Own: ...\n", ""),
            )
        ),
        ("class Item(Permission): ...\n", "session.expire_all()\nreturn item.name  # CV037"),
        ("class Item:\n    size: int\n", "session.expire_all()\nreturn item.size"),
        ("class Item(Permission): ...\n", "item = None\nsession.expire_all()\nreturn item.name"),
        ("class Item(Permission): ...\n", "session.expire_all()\nitem = made()\nreturn item.name"),
        # What a relationship gives.
        *(
            (
                f"class Part(Base):\n    item: Mapped['Item'] = relationship()\nclass Item(Base):\n    part{part}\n",
                "return [one.item for one in session.get(Item, 1).part]  # CV045 CV045",
            )
            for part in (
                " = relationship('Part')",
                " = relationship('app.models.Part')\ndef local():\n    class Part(Base): ...",
                " = relationship(Part)",
                " = relationship(lambda: Part)",
                ": 'Mapped[list[Part]]' = relationship()",
                ": Mapped['set[Part]'] = relationship()",
                ": 'list[Part]' = relationship('Part')",
                ": Mapped[list['Part']] = relationship('Part', uselist=True)",
            )
        ),
        (
            (
                "class Part(Base):\n    item: Mapped['Item'] = relationship()\nclass Item(Base):\n"
                "    part = relationship(vendor.made())\n"
            ),
            "return session.get(Item, 1).part.item  # CV038 CV045",
        ),
        *(
            (f"class Item(Base):\n    owner{owner}\n", "return session.get(Item, 1).owner.roles  # CV045 CV045")
            for owner in (" = relationship('User')", " = relationship(User)", ": Mapped[User | None] = relationship()")
        ),
        # Relationships of a base, and one that a class replaces, or that a base may which is not known.
        *(
            (
                (
                    "import abc\nfrom sqlalchemy.ext.asyncio import AsyncAttrs\nOwn = declarative_base()\n"
                    f"class Top:\n    part: Mapped['Item'] = relationship()\nclass Item({bases}, Top): ...\n"
                ),
                f"return session.get(Item, 1).part{code}",
            )
            for bases, code in (
                *((base, "  # CV045") for base in ("abc.ABC", "AsyncAttrs", "Own", "RecordInfoMixin")),
                ("vendor.Mixin", ""),
            )
        ),
        (
            "class Top(Base):\n    part: Mapped['Item'] = relationship()\nclass Item(Top): ...\n",
            "return session.get(Item, 1).part  # CV045",
        ),
        (
            "class Top(Base):\n    part: Mapped['Item'] = relationship()\nclass Item(Top):\n    part = None\n",
            "return session.get(Item, 1).part",
        ),
        ("class Item(User):\n    part: Mapped['Item'] = relationship()\n", "return session.get(Item, 1).part  # CV045"),
        ("class Item(User):\n    part: Mapped['Item'] = relationship()\n", "return session.get(User, 1).part"),
        # What a class replaces of a model of kwik.
        ("class Item(User): ...\n", "return session.get(Item, 1).permissions  # CV045"),
        (
            "class Item(User):\n    @property\n    def permissions(self): ...\n",
            "return session.get(Item, 1).permissions",
        ),
    ],
)
def test_definitions_of_models(tmp_path: Path, models: str, body: str) -> None:
    """The definition of an attribute is read in the class or a base, in every form that SQLAlchemy knows."""
    source = (
        f"from app.models import Item, User\n{GET}def route(session: Session, item: Item):\n{indent(body, '    ')}\n"
    )
    check(tmp_path, source, models=ITEM + models)


@pytest.mark.parametrize(
    ("crud", "body"),
    [
        ("class Items(AutoCRUD[UserCtx, Item, BaseModel, BaseModel, int]): ...\n", "items.get({}).part  # CV045"),
        ("class Items(AutoCRUD[Item, BaseModel, BaseModel]): ...\n", "items.get({}).part  # CV045"),
        (
            "class Top(AutoCRUD[UserCtx, Item, BaseModel, BaseModel, int]): ...\nclass Items(Top): ...\n",
            "items.get({}).part  # CV045",
        ),
        ("class Items(AutoCRUD): ...\n", "items.get({}).part  # CV038"),
        (
            "class Items(AutoCRUD[UserCtx, Item, BaseModel, BaseModel, int]):\n    select_options = ()\n",
            "items.get({}).part  # CV045",
        ),
        (
            (
                "class Items(AutoCRUD[UserCtx, Item, BaseModel, BaseModel, int]):\n"
                "    if made:\n        select_options = ()\n    else:\n        select_options = made()\n"
            ),
            "items.get({}).part  # CV038",
        ),
        (
            "class Items(Hook, AutoCRUD[UserCtx, Item, BaseModel, BaseModel, int]): ...\n",
            "items.get({}).part  # CV038",
        ),
        (
            "class Top[M](AutoCRUD[UserCtx, M, BaseModel, BaseModel, int]): ...\nclass Items(Top[Item]): ...\n",
            "items.get({}).part  # CV045",
        ),
        ("from kwik.crud.users import _CRUDUsers\nclass Items(_CRUDUsers): ...\n", "items.get({}).part"),
        ("Items = made\n", "items.get({}).part"),
        (
            "class Items(AutoCRUD[UserCtx, Item, BaseModel, BaseModel, int]):\n    def fetch(self) -> Item: ...\n",
            "items.fetch().part  # CV038",
        ),
        # A base that is not known may have the method.
        (
            "class Items(Hook, AutoCRUD[UserCtx, Item, BaseModel, BaseModel, int]): ...\n",
            "items.create(obj_in=1, context=ctx).part  # CV038",
        ),
        (
            "class Items(Hook, AutoCRUD[UserCtx, Item, BaseModel, BaseModel, int]):\n    select_options = ()\n",
            "items.get({}).part  # CV038",
        ),
        (
            "class Items(Hook, AutoCRUD[UserCtx, Item, BaseModel, BaseModel, int]): ...\n",
            "items.authenticate({}).part",
        ),
        ("class Items(AutoCRUD):\n    def fetch(self) -> Item: ...\n", "items.fetch().part  # CV038"),
    ],
)
def test_model_of_a_crud_class(tmp_path: Path, crud: str, body: str) -> None:
    """The model is a type argument of the class or of one of its bases."""
    source = (
        "from kwik.crud import AutoCRUD, UserCtx\nfrom app.models import Item\n"
        f"{crud}items = Items()\n{GET}def route(ctx: Context):\n    return {body.format('entity_id=1, context=ctx')}\n"
    )
    models = "class Item(Base):\n    part: Mapped['Item'] = relationship()\n"
    check(tmp_path, source, models=ITEM + models)


STORE = (
    "from kwik.crud import AutoCRUD, UserCtx\nfrom kwik.models import Base, User\nfrom sqlalchemy import select\n"
    "from sqlalchemy.orm import joinedload, selectinload\nfrom app.crud import books\n"
    "from app.models import Book, Shelf, Volume\n"
    "def with_books():\n    return select(Shelf).options(joinedload(Shelf.books))\n"
    "def books_too():\n    return [selectinload(Shelf.books)]\n"
    "def any_shelf():\n    return select(Shelf)\n"
    "class Top[M: Base](AutoCRUD[UserCtx, M, BaseModel, BaseModel, int]):\n"
    "    def get_or_404(self, entity_id, context: UserCtx) -> M:\n"
    "        found = self.get(entity_id=entity_id, context=context)\n        if found is None:\n"
    "            raise KeyError(entity_id)\n        return found\n"
    "    def get_if_exist(self, *, entity_id, context: UserCtx):\n"
    "        return super().get_if_exist(entity_id=entity_id, context=context)\n"
    "    def get_loose(self, context: UserCtx) -> M:\n        return context.session.scalar(context.stmt)\n"
    "    def newest(self, context: UserCtx):\n        return context.session.scalar(self._ordered())\n"
    "    def get_user(self, context: UserCtx):\n        return context.session.scalar(select(User))\n"
    "    def get_label(self, context: UserCtx):\n"
    "        return context.session.scalar(select(self.model)).shelf.label  # CV038\n"
    "    def _ordered(self):\n        return select(self.model).options(*self.select_options).order_by(self.model.id)\n"
    "class Shelves(AutoCRUD[UserCtx, Shelf, BaseModel, BaseModel, int]):\n"
    "    def _select(self):\n        return select(Shelf).options(selectinload(Shelf.books))\n"
    "    def get_full(self, context: UserCtx):\n        return context.session.scalars(self._select()).all()\n"
    "    def get_one_full(self, context: UserCtx):\n        return context.session.scalar(with_books())\n"
    "    def get_raw(self, context: UserCtx) -> object:\n        return context.session.scalar(context.stmt)\n"
    "    def get_ids(self, context: UserCtx) -> list[int]:\n"
    "        return context.session.scalars(select(Shelf.id)).all()\n"
    "    def get_book(self, context: UserCtx) -> Book | None:\n"
    "        return context.session.scalar(context.stmt)\n"
    "    def get_books(self, context: UserCtx) -> 'list[Book] | None':\n"
    "        return context.session.scalars(context.stmt).all()\n"
    "    def create(self, *, obj_in, context: UserCtx):\n"
    "        shelf = super().create(obj_in=obj_in, context=context)\n"
    "        context.session.refresh(shelf, ['label'])\n        return shelf\n"
    "    def update(self, *, entity_id, obj_in, context: UserCtx):\n"
    "        return super().update(entity_id=entity_id, obj_in=obj_in, context=context)\n"
    "    def put(self, context: UserCtx):\n        shelf = Shelf(name='x')\n        context.session.add(shelf)\n"
    "        context.session.flush()\n        return shelf\n"
    "    def touch(self, shelf: Shelf) -> Shelf:\n        made(shelf)\n        return shelf\n"
    "    def rows(self, context: UserCtx):\n        return context.session.execute(select(Book, Shelf))\n"
    "    def book_of(self, context: UserCtx):\n        return books.get(entity_id=1, context=context)\n"
    "    def get_extra(self, context: UserCtx):\n        return context.session.get(Volume, 1).extra  # CV045\n"
    "    def get_kept(self) -> list[Shelf]:\n        return made.shelves\n"
    "    def get_again(self, context: UserCtx):\n        return self.get_again(context)\n"
    "    def count(self, context: UserCtx) -> int:\n        return context.session.scalar(select(Shelf.id))\n"
    "class Bare(Top[Book]): ...\n"
    "class Eager(Top[Book]):\n    select_options = (selectinload(Book.shelf),)\n"
    "    def get_eager(self, context: UserCtx):\n        return context.session.scalar(select(self.model))\n"
    "class Older(Eager):\n    def get(self, *, entity_id, context: UserCtx):\n"
    "        return super().get(entity_id=entity_id, context=context)\n"
    "shelves = Shelves()\nbare = Bare()\neager = Eager()\nolder = Older()\n"
)
USES = "from app.store import eager, older, bare, shelves\n" + "".join(
    f"{GET}def use{i}(ctx: Context):\n    {call}\n"
    for i, call in enumerate(
        (
            *(f"shelves.{name}(ctx)" for name in ("get_full", "get_one_full", "get_raw", "get_book", "get_books")),
            *(
                f"shelves.{name}(ctx)"
                for name in ("put", "count", "get_ids", "get_again", "rows", "book_of", "get_extra")
            ),
            *("bare.get_or_404(1, ctx)", "bare.get_loose(ctx)", "eager.newest(ctx)"),
            *("bare.get_user(ctx)", "eager.get_eager(ctx)", "bare.get_label(ctx)"),
            *("shelves.create(obj_in=1, context=ctx)", "shelves.update(entity_id=1, obj_in=1, context=ctx)"),
            "older.get(entity_id=1, context=ctx)",
            "eager.get_if_exist(entity_id=1, context=ctx)",
        )
    )
)
"""Routes that bring the methods into the event loop."""


@pytest.mark.parametrize(
    "body",
    [
        # Statements and options that other functions make.
        "return session.scalar(with_books()).books",
        "return session.scalar(with_books()).label  # CV045",
        "return session.scalar(select(Shelf).options(*books_too())).books",
        "return session.scalar(any_shelf().options(selectinload(Shelf.label))).label",
        "return session.scalar(any_shelf()).label  # CV045",
        "return shelves.get_full(ctx)[0].books",
        "return shelves.get_full(ctx)[0].label  # CV045",
        "return shelves.get_one_full(ctx).books, shelves.get_one_full(ctx).label  # CV045",
        # The class is that of the annotation, else the model of the class.
        "return shelves.get_raw(ctx).books, shelves.get_raw(ctx).shelf  # CV038",
        "return shelves.get_book(ctx).books, shelves.get_book(ctx).shelf  # CV038",
        "return [book.shelf or book.books for book in shelves.get_books(ctx)]  # CV038",
        # A base with a type parameter works with the model and the options of the class it is called on.
        "return bare.get_or_404(1, ctx).shelf  # CV045",
        "return bare.get_or_404(1, ctx).books",
        "return eager.get_or_404(1, ctx).shelf",
        "return eager.get_or_404(1, ctx).other  # CV045",
        "return bare.newest(ctx).shelf  # CV045",
        "return eager.newest(ctx).shelf, eager.newest(ctx).other  # CV045",
        "return older.get(entity_id=1, context=ctx).shelf, older.get_or_404(1, ctx).shelf",
        # Every method is read, also one that takes the place of that of kwik.
        "return shelves.create(obj_in=1, context=ctx).label",
        "return shelves.create(obj_in=1, context=ctx).books  # CV045",
        "return shelves.update(entity_id=1, obj_in=1, context=ctx).books  # CV045",
        "return shelves.put(ctx).books  # CV045",
        "return shelves.rows(ctx).first()[1].label  # CV045",
        "return bare.get_loose(ctx).shelf  # CV038",
        "return [shelf.label for shelf in shelves.get_kept()]  # CV038",
        "return shelves.get_extra(ctx).label  # CV038",
        "return shelves.book_of(ctx).shelf, shelves.book_of(ctx).books  # CV045",
        "return eager.get_if_exist(entity_id=1, context=ctx).shelf",
        "return bare.get_if_exist(entity_id=1, context=ctx).shelf  # CV045",
        "return shelves.touch(given).books",
        "return shelves.count(ctx).books, shelves.get_ids(ctx)[0].books, shelves.get_again(ctx).books",
    ],
)
def test_methods_of_a_crud_class(tmp_path: Path, body: str) -> None:
    """The methods of the project are read for what they load, with the functions that make their statements."""
    source = f"{OBJECTS}from app.store import any_shelf, books_too, eager, older, bare, shelves, with_books\n"
    body = indent(body, "    ").strip()
    check(tmp_path, f"{source}{ROUTE}{body}\n", models=MODELS, crud=CRUD, store=STORE, uses=USES)


def test_message_on_what_a_method_loads(tmp_path: Path) -> None:
    """The entry names the model that is loaded, and where its options are."""
    body = (
        "made(shelves.get_full(ctx)[0].label)  # CV045\nmade(bare.get_or_404(1, ctx).shelf)  # CV045\n"
        "made(shelves.put(ctx).books)  # CV045\nmade(shelves.get_raw(ctx).label)  # CV038\n"
        "made(bare.newest(ctx).shelf)  # CV045\nmade(bare.get_user(ctx).roles)  # CV045\n"
        "made(older.get_eager(ctx).other)  # CV045\nmade(bare.get_label(ctx).book)  # CV038"
    )
    source = f"{OBJECTS}from app.store import bare, older, shelves\n{ROUTE}{indent(body, '    ').strip()}\n"
    files = {"models": MODELS, "crud": CRUD, "store": STORE, "uses": USES}
    statement, options, new, unseen, shared, fixed, inherited, below, *_ = check(tmp_path, source, **files)
    load = "load it with the object: `selectinload({})` in {}"
    assert statement.fix == load.format("Shelf.label", "the statement of `app.store.Shelves.get_full`")
    assert options.fix == load.format("Book.shelf", "the `select_options` of `Bare`")
    assert new.fix == 'load it before, by its name: `await ctx.session.refresh(..., ["books"])`'
    assert unseen.fix == load.format("Shelf.label", "the statement of `app.store.Shelves.get_raw`")
    assert "`Shelf.label`" in unseen.message
    # The statement of a base that other classes use too cannot name the model of one of them.
    assert shared.fix == load.format(
        "Book.shelf",
        "the `select_options` of `Bare`, unless they have it, which the statement of `app.store.Top.newest` "
        "has to apply: `.options(*self.select_options)`",
    )
    assert "`Label.book`" in below.message
    assert "in the `select_options` of `Bare`, unless they have it" in below.fix
    assert fixed.fix == load.format("User.roles", "the statement of `app.store.Top.get_user`")
    assert inherited.fix == load.format("Book.other", "the statement of `app.store.Eager.get_eager`")


# -- a project with all of it ----------------------------------------------------------------------------------


def test_project_with_every_kind_of_entry(tmp_path: Path) -> None:
    """All rules together, in several modules and the tests: these entries and no others, in a stable order."""
    api = (
        "from sqlalchemy import select\nfrom sqlalchemy.orm import selectinload\nfrom fastapi import Request\n"
        "from kwik.crud.autocrud import _sort_query, sort_query  # CV080\n"
        "from app.crud import books, loaded\nfrom app.models import Book, Shelf\nfrom app import steps\n"
        "def find(session: Session, title):\n    stmt = select(Book).where(Book.title == title)\n"
        "    return session.scalars(stmt).all()\n"
        "@router.get('/one')\ndef one(session: Session, ctx: Context):\n"
        "    book = books.get(entity_id=1, context=ctx)\n    book.title = 'x'\n    session.flush()\n"
        "    made(book.changed, book.title)  # CV037\n    return book.shelf.name  # CV045\n"
        "@router.get('/two')\ndef two(session: Session, request: Request):\n"
        "    with request.app.state.SessionLocal() as other:\n        other.scalar(1)\n"
        "    made(request.app.state.SessionLocal)  # CV036\n"
        "    count = session.query(Book).count()  # CV039\n    return count, [b.title for b in find(session, 'x')]\n"
        "@router.get('/three')\ndef three(session: Session, stmt):\n    for item in session.scalars(stmt):\n"
        "        made(item.shelf)  # CV038\n    book = session.scalar(select(Book).options(selectinload(Book.shelf)))\n"
        "    session.expire(book, ['title'])\n    return book.title, book.shelf.books  # CV037 CV045\n"
        "@router.get('/four')\ndef four(ctx: Context):\n    return loaded.get(entity_id=1, context=ctx).shelf\n"
    )
    steps = (
        "from kwik.testing import fixtures\ndef clean(session: Session):  # CV021\n    session.execute(1)\n"
        "def count(session: Session):  # CV021\n    return session.query(1).count()\nSTEPS = (clean, count)\n"
        "client = fixtures.WorkerClient  # CV080\n"
    )
    kept = (
        "from app.models import Book\ndef main():\n    with create_session(create_engine()) as session:\n"
        "        book = session.get(Book, 1)\n        session.expire(book)\n        print(book.title, book.shelf)\n"
    )
    tests = (
        "from app.models import Book\nfrom app.crud import books\n"
        "def test_one(session, admin_context):\n    book = books.get_if_exist(entity_id=1, context=admin_context)\n"
        "    session.expire_all()\n    assert book.title\n    assert session.query(Book).count()\n"
        "    assert book.shelf\n"
        "def test_two(sync_session):\n    book = sync_session.get(Book, 1)\n    assert book.shelf\n"
    )
    tests = (
        tests.replace("assert book.title\n", "assert book.title  # CV037\n")
        .replace("count()\n", "count()  # CV039\n")
        .replace("assert book.shelf\ndef", "assert book.shelf  # CV037\ndef")
    )
    files = {"steps": steps, "kept": kept, "models": MODELS, "crud": CRUD}
    first = check(tmp_path, api, tests, **files)
    assert {entry.code for entry in first} == {"CV021", "CV036", "CV037", "CV038", "CV039", "CV045", "CV080"}
    assert first == sorted(first)


def test_a_function_with_the_name_of_a_class(tmp_path: Path) -> None:
    """It is read like any other, although the name stands for the class."""
    function = "def read(session: Session):  # CV021\n        return session.query(1)"
    check(tmp_path, f"if made():\n    {function}\nelse:\n    class read: ...\n")


def test_reading_changes_nothing(tmp_path: Path) -> None:
    """The entries are the same each time, and those of the analysis stay as they are."""
    analysis = analysed(tmp_path, f"{GET}def route(session: Session):\n    return session.query(1)\n")
    before = analysis.entries
    assert entries_of(analysis) == entries_of(analysis)
    assert analysis.entries == before
