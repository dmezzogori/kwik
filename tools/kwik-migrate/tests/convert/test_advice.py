"""Tests for what entries tell people to do about threads, tables and context managers, and that it ends in no entry."""

from pathlib import Path

import pytest
from kwik_migrate.convert import findings
from kwik_migrate.report import Entry

from .conftest import write_files
from .snippets import Project, convert_analysed, convert_files

IMPORTS = (
    "import asyncio\nimport threading\nfrom concurrent.futures import ThreadPoolExecutor\n"
    "from fastapi import APIRouter\nfrom kwik.concurrency import run_blocking\n"
    "from kwik.crud import Context, crud_users\nfrom kwik.database import "
    "create_engine, create_session, create_session_factory, session_scope\n"
    "from sqlalchemy import event\nfrom sqlalchemy.orm import Session\nfrom vendor import made\n"
    "router = APIRouter()\nengine = create_engine('x')\npool = ThreadPoolExecutor()\n"
)
GET = "crud_users.get(entity_id=1, context=None)"
ROUTE = f"@router.get('/')\ndef route(session: Session):\n    {GET}\n    "
SHARED = "@router.get('/s')\ndef shared():\n    with create_session(engine) as s:\n        s.commit()\n"
"""A route with a session of the engine of the module, which becomes async."""
OWN = "    with create_session(create_engine('y')) as s:\n        "
PLACE = (
    "make `{}` an `async def` with an async session, and await it in the place of the thread, or give it to "
    "`BackgroundTasks` of FastAPI when the request is not to wait for it"
)
OR_LEAVE = "; or give it a sync engine of its own, and leave it there"


def convert_(tmp_path: Path, source: str, settings: str = "") -> Project:
    """Convert a module ``app.m`` twice."""
    return convert_files(tmp_path, {"pyproject.toml": settings, "src/app/m.py": IMPORTS + source})


def next_run(tmp_path: Path, result: Project) -> list[Entry]:
    """Return the entries of a converted project that nobody has corrected."""
    return convert_files(tmp_path, {"pyproject.toml": ""} | result.files).entries


def text_of(entry: Entry, source: str) -> str:
    """Return the line of the source that an entry is at."""
    return (IMPORTS + source).splitlines()[entry.line - 1].strip()


# -- threads ---------------------------------------------------------------------------------------------------


START = ["threading.Thread(target=load).start()", "pool.submit(load)", "threading.Timer(1, load).start()"]


@pytest.mark.parametrize("start", START)
def test_a_thread_with_a_session_of_its_own(tmp_path: Path, start: str) -> None:
    """With an engine of its own as well, it works as before, and there is nothing to do."""
    assert convert_(tmp_path, f"def load():\n{OWN}s.commit()\n{SHARED}{ROUTE}{start}\n").entries == []


@pytest.mark.parametrize(
    ("source", "line", "used", "fix"),
    [
        # A session of its own that kwik gets: one cause, and one entry.
        (
            f"def load():\n{OWN}crud_users.get(entity_id=1, context=Context(session=s, user=None))\n",
            "crud_users.get(entity_id=1, context=Context(session=s, user=None))",
            "`kwik.crud.autocrud.AutoCRUD.get`",
            PLACE.format("load"),
        ),
        # Several calls.
        (
            f"def load():\n    {GET}\n    crud_users.get_multi(context=None)\n    {GET}\n",
            GET,
            "`kwik.crud.autocrud.AutoCRUD.get` and `kwik.crud.autocrud.AutoCRUD.get_multi`",
            PLACE.format("load"),
        ),
        # The engine becomes an async one.
        (
            "def load():\n    with create_session(engine) as s:\n        s.commit()\n",
            "with create_session(engine) as s:",
            "`kwik.database.create_session`",
            PLACE.format("load") + OR_LEAVE,
        ),
    ],
)
def test_a_thread_that_needs_a_coroutine(tmp_path: Path, source: str, line: str, used: str, fix: str) -> None:
    """The thread has one entry, which says what takes its place, in this run and in the next."""
    source = f"{source}{SHARED}{ROUTE}pool.submit(load)\n"
    result = convert_(tmp_path / "first", source)
    [entry] = result.entries
    assert (entry.code, text_of(entry, source), entry.fix) == ("CV030", line, fix)
    assert entry.message == f"`app.m.load` uses {used}, and runs in a thread, where nothing can await"
    [again] = next_run(tmp_path / "again", result)
    assert (again.message, again.fix) == (entry.message, entry.fix)


def test_an_object_that_a_thread_makes_with_a_coroutine(tmp_path: Path) -> None:
    """Its ``__init__`` cannot await, and no engine helps."""
    source = f"class Job:\n    def __init__(self):\n        {GET}\ndef load():\n    Job()\n{ROUTE}pool.submit(load)\n"
    [entry] = convert_(tmp_path, source).entries
    assert (entry.code, entry.fix) == ("CV030", "await it before, and give the object what it needs")


def test_a_session_that_a_thread_is_given(tmp_path: Path) -> None:
    """It is one of the request, and the function calls another one that is converted."""
    source = (
        f"def helper(s: Session):\n    s.commit()\ndef load(s: Session):\n    helper(s)\n{ROUTE}helper(session)\n    "
    )
    result = convert_(tmp_path / "first", f"{source}pool.submit(load, session)\n")
    [entry] = result.entries
    assert (entry.code, entry.fix) == ("CV030", PLACE.format("load"))
    # What it calls is a coroutine function by then.
    [again] = next_run(tmp_path / "again", result)
    assert (again.code, again.severity, again.fix) == ("CV010", "edit", entry.fix)


@pytest.mark.parametrize(
    ("load", "corrected"),
    [
        (
            f"def load():\n{OWN}crud_users.get(entity_id=1, context=Context(session=s, user=None))\n",
            f"async def load():\n{OWN}crud_users.get(entity_id=1, context=Context(session=s, user=None))\n",
        ),
        (
            "def load():\n    with create_session(engine) as s:\n        s.commit()\n",
            "async def load():\n    with create_session(engine) as s:\n        s.commit()\n",
        ),
    ],
)
def test_a_coroutine_in_the_place_of_a_thread(tmp_path: Path, load: str, corrected: str) -> None:
    """In the source as it was, the conversion does the rest: it enters the session and awaits what uses it."""
    before = convert_(tmp_path / "before", f"{load}{SHARED}{ROUTE}pool.submit(load)\n")
    assert [entry.code for entry in before.entries] == ["CV030"]
    route = ROUTE.replace("def route", "async def route")
    after = convert_(tmp_path / "after", f"{corrected}{SHARED}{route}await load()\n")
    assert after.entries == []
    assert "    async with create_async_session(" in after.files["src/app/m.py"].partition("async def load")[2]


def test_a_background_task_in_the_place_of_a_thread(tmp_path: Path) -> None:
    """The request does not wait for it, as before."""
    load = "async def load():\n    with create_session(engine) as s:\n        s.commit()\n"
    route = "@router.get('/')\nasync def route(tasks: BackgroundTasks):\n    tasks.add_task(load)\n"
    after = convert_(tmp_path, f"from fastapi import BackgroundTasks\n{load}{SHARED}{route}")
    assert after.entries == []
    source = after.files["src/app/m.py"].partition("async def load")[2]
    assert "    async with create_async_session(engine) as s:\n        await s.commit()\n" in source
    assert "\n    tasks.add_task(load)\n" in source


def test_an_engine_of_its_own_in_a_thread(tmp_path: Path) -> None:
    """The other thing to do ends in no entry as well."""
    load = "def load():\n    with create_session(own) as s:\n        s.commit()\nown = create_engine('y')\n"
    assert convert_(tmp_path, f"{load}{SHARED}{ROUTE}pool.submit(load)\n").entries == []


@pytest.mark.parametrize(
    "load",
    [
        "def load():\n    with Session({}) as s:\n        s.commit()\n",
        "def load():\n    maker = sessionmaker({})\n    with maker() as s:\n        s.commit()\n",
        "maker = sessionmaker({})\ndef load():\n    with maker() as s:\n        s.commit()\n",
    ],
)
def test_a_sync_session_by_hand_in_a_thread(tmp_path: Path, load: str) -> None:
    """No conversion enters it with ``async with`` there: it says what the entry of a session of kwik says."""
    start = "from sqlalchemy.orm import sessionmaker\nown = create_engine('y')\n"
    before = convert_(tmp_path / "before", f"{start}{load.format('engine')}{SHARED}{ROUTE}pool.submit(load)\n")
    [entry] = before.entries
    assert (entry.code, entry.fix) == ("CV024", PLACE.format("load") + OR_LEAVE)
    [again] = next_run(tmp_path / "again", before)
    assert (again.message, again.fix) == (entry.message, entry.fix)
    # Either of the two ends in nothing to edit.
    route = ROUTE.replace("def route", "async def route")
    by_hand = "async def load():\n    async with create_async_session(engine) as s:\n        await s.commit()\n"
    corrected = f"from kwik.database import create_async_session\n{by_hand}{SHARED}{route}await load()\n"
    assert convert_(tmp_path / "coroutine", corrected).entries == []
    left = convert_(tmp_path / "own", f"{start}{load.format('own')}{SHARED}{ROUTE}pool.submit(load)\n")
    assert [entry for entry in left.entries if entry.severity == "edit"] == []


LOCAL = "Local = create_session_factory({})\n"
FROM_LOCAL = SHARED.replace("create_session(engine)", "Local()")
"""A route with a session of the factory of the module, which becomes an async one with its engine."""


@pytest.mark.parametrize("start", START[:2])
@pytest.mark.parametrize(
    ("load", "line", "fix"),
    [
        (
            "def load():\n    with Local() as s:\n        s.commit()\n",
            "with Local() as s:",
            PLACE.format("load") + OR_LEAVE,
        ),
        ("def load():\n    s = Local()\n    s.commit()\n", "s.commit()", PLACE.format("load") + OR_LEAVE),
        (
            "def load():\n    with session_scope(session=Local()) as s:\n        s.commit()\n",
            "with session_scope(session=Local()) as s:",
            PLACE.format("load") + OR_LEAVE,
        ),
        # What only makes the session is right with an async one too.
        (
            (
                "class Job:\n    def __init__(self):\n        self.s = Local()\n"
                "def load():\n    job = Job()\n    job.s.commit()\n"
            ),
            "job.s.commit()",
            PLACE.format("load") + OR_LEAVE,
        ),
        # No ``__init__`` is a coroutine.
        (
            (
                "class Job:\n    def __init__(self):\n        with Local() as s:\n            s.commit()\n"
                "def load():\n    Job()\n"
            ),
            "with Local() as s:",
            "give it a sync engine of its own, and leave it there",
        ),
    ],
)
def test_a_thread_with_the_session_factory_of_the_application(
    tmp_path: Path, load: str, line: str, fix: str, start: str
) -> None:
    """What it makes is an async session, although the call of the factory is given nothing."""
    source = f"{LOCAL.format('engine')}{load}{FROM_LOCAL}{ROUTE}{start}\n"
    result = convert_(tmp_path / "first", source)
    [entry] = result.entries
    assert (entry.code, entry.fix, text_of(entry, source)) == ("CV030", fix, line)
    assert [again.code for again in next_run(tmp_path / "again", result)] == ["CV030"]
    # With an engine of its own, the factory makes sync sessions as before.
    own = f"Own = create_session_factory(create_engine('y'))\n{load.replace('Local', 'Own')}"
    source = f"{LOCAL.format('engine')}{own}{FROM_LOCAL}{ROUTE}{start}\n"
    assert convert_(tmp_path / "own", source).entries == []


ROWS = (
    "class Rows:\n    def __init__(self, s: Session):\n        self.s = s\n    def lines(self):\n"
    "        for row in self.s.scalars(1):\n            yield row\n"
)
STREAM = "@router.get('/')\ndef route(session: Session):\n    return made({}(session).lines())\n"
"""A route that gives the generator to a response, which reads it in the event loop."""
BOTH = "make it an async generator, which `async for` and `StreamingResponse` read, when the thread goes as well"


def test_a_generator_that_a_thread_and_a_route_read(tmp_path: Path) -> None:
    """The thread is right with its own engine: the entry names the route, for which there has to be another one."""
    thread = f"def load():\n{OWN}print(list(Rows(s).lines()))\n@router.post('/')\ndef start():\n    pool.submit(load)\n"
    [entry] = convert_(tmp_path / "before", f"{ROWS}{thread}{STREAM.format('Rows')}").entries
    assert entry.message == (
        "`app.m.Rows.lines` uses `AsyncSession.scalars`, and is a plain generator, which cannot await: it is called "
        "in the event loop, by `app.m.route`, and a thread reads it with a sync engine of its own"
    )
    assert entry.fix == (
        "write another one for `app.m.route`, an async generator, which `async for` and `StreamingResponse` read, and "
        "keep this one for the thread"
    )
    again = (
        "class AsyncRows:\n    def __init__(self, s: AsyncSession):\n        self.s = s\n    async def lines(self):\n"
        "        for row in await self.s.scalars(1):\n            yield row\n"
    )
    source = f"from sqlalchemy.ext.asyncio import AsyncSession\n{ROWS}{again}{thread}{STREAM.format('AsyncRows')}"
    assert convert_(tmp_path / "after", source).entries == []


def test_a_generator_that_a_thread_and_a_route_read_with_one_engine(tmp_path: Path) -> None:
    """The entry of the thread says that it needs an engine of its own, or none: that of the generator fits both."""
    thread = (
        "def load():\n    with create_session(engine) as s:\n        print(list(Rows(s).lines()))\n"
        "@router.post('/')\ndef start():\n    pool.submit(load)\n"
    )
    result = convert_(tmp_path / "before", f"{ROWS}{thread}{SHARED}{STREAM.format('Rows')}")
    [generator, session] = result.entries
    assert session.fix == PLACE.format("load") + OR_LEAVE
    assert generator.message.endswith("in the event loop, by `app.m.route`, and a thread reads it too")
    assert generator.fix == (
        f"{BOTH}; or write another one for `app.m.route`, and give the thread a sync engine of its own"
    )
    source = (
        ROWS.replace("def lines", "async def lines").replace("in self.s", "in await self.s")
        + "async def load():\n    async with create_async_session(engine) as s:\n"
        "        print([one async for one in Rows(s).lines()])\n"
        "@router.post('/')\nasync def start():\n    await load()\n"
    )
    source = f"from kwik.database import create_async_session\n{source}{SHARED}{STREAM.format('Rows')}"
    assert convert_(tmp_path / "after", source).entries == []


def test_a_generator_that_only_a_thread_reads(tmp_path: Path) -> None:
    """With an engine of its own it works as before, as any other function there."""
    start = f"{ROUTE}pool.submit(load)\n"
    own = f"def load():\n{OWN}print(list(Rows(s).lines()))\n"
    assert convert_(tmp_path / "own", f"{ROWS}{own}{SHARED}{start}").entries == []
    given = "def load(s: Session):\n    print(list(Rows(s).lines()))\n"
    result = convert_(tmp_path / "given", f"{ROWS}{given}{ROUTE}pool.submit(load, session)\n")
    [entry] = [one for one in result.entries if "`app.m.Rows.lines` uses" in one.message]
    fix = f"make it an async generator, which `async for` reads, or return a list{OR_LEAVE}"
    assert (entry.code, entry.fix) == ("CV030", fix)


def test_a_thread_whose_function_a_route_calls_too(tmp_path: Path) -> None:
    """There its sync session blocks the event loop."""
    result = convert_(tmp_path, f"def load():\n{OWN}s.commit()\n{SHARED}{ROUTE}load()\n    pool.submit(load)\n")
    assert [entry.code for entry in result.entries] == ["CV030"]


def test_a_session_of_a_thread_that_a_route_uses(tmp_path: Path) -> None:
    """The one that makes it runs in a thread, and the one that uses it does not."""
    source = (
        "class Own:\n    s: Session\n    def __init__(self):\n        self.s = None\n    def load(self):\n"
        "        self.s = create_session(create_engine('y'))\n"
        f"{ROUTE}own = Own()\n    pool.submit(own.load)\n    own.s.commit()\n"
    )
    [entry] = convert_(tmp_path, source).entries
    assert (entry.code, entry.fix) == ("CV030", PLACE.format("load"))  # it has an engine of its own already


@pytest.mark.parametrize(
    ("maker", "uses", "needs"),
    [
        ("create_engine", "with create_session(KEPT[1]) as s:\n        s.commit()", ""),
        ("create_session", "KEPT[1].commit()", "; it needs an async engine"),
        ("create_session_factory", "with KEPT[1]() as s:\n        s.commit()", "; it needs an async engine"),
    ],
)
def test_what_a_plain_function_keeps_for_a_route(tmp_path: Path, maker: str, uses: str, needs: str) -> None:
    """To add the function to ``async_roots`` changes nothing: it has nothing to await."""
    source = f"KEPT = {{}}\ndef keep(name, given):\n    KEPT[name] = {maker}(given)\n{ROUTE}{uses}\n"
    [entry] = convert_(tmp_path, source).entries
    new = f"kwik.database.{maker.replace('create', 'create_async')}"
    assert entry.code == "CV022"
    assert entry.fix == f"call `{new}` in its place, which needs no `await`, and convert again{needs}"


def test_a_session_that_is_made_where_it_is_used(tmp_path: Path) -> None:
    """The entry of code that cannot await does not name one function twice, nor tell it to give itself something."""
    source = f"class Rows:\n    def __len__(self):\n    {OWN}    return s.scalar(1)\n{ROUTE}len(Rows())\n"
    for entry in convert_(tmp_path, source).entries:
        assert entry.message.count("`app.m.Rows.__len__`") == 1
        assert "give it to this code" not in (entry.fix or "")


# -- tables ----------------------------------------------------------------------------------------------------


PER_USER = f"def per_user(kind):\n    return {GET}\n"
NONE = "def none(kind):\n    return 0\n"
TABLE = "TABLE = {'none': none, 'user': per_user}\n"
EVERY = (
    ". Every function of the table has to be a coroutine: add those that use a session to `async_roots`, and write "
    "`async def` before the others, and before what a test puts there"
)


@pytest.mark.parametrize(
    ("caller", "fix"),
    [
        (
            "def discount(name, kind):\n    return TABLE[name](kind)\n",
            "await the call in line 20, make the function around it `async def`, and await what calls that",
        ),
        ("async def discount(name, kind):\n    return TABLE[name](kind)\n", "await the call in line 20"),
        (
            "async def discount(name, kind):\n    return pool.submit(TABLE[name], kind)\n",
            "await the call in the place of the thread in line 20",
        ),
        ("", findings.ADD_ROOT.format("app.m")),
    ],
)
def test_a_table_of_functions(tmp_path: Path, caller: str, fix: str) -> None:
    """One of them that computes only is no coroutine function by itself, and awaiting it would raise."""
    [entry] = convert_(tmp_path, f"{PER_USER}{NONE}{TABLE}{caller}").entries
    assert (entry.code, entry.fix) == ("CV022", fix + EVERY)


def test_a_table_whose_functions_are_coroutines(tmp_path: Path) -> None:
    """The advice, carried out as it is written, leaves nothing to say or to convert."""
    settings = '[tool.kwik-migrate]\nasync_roots = ["app.m:per_user"]\n'
    caller = "async def discount(name, kind):\n    return await TABLE[name](kind)\n"
    result = convert_(tmp_path, f"{PER_USER}async {NONE}{TABLE}{caller}{ROUTE}discount('none', 1)\n", settings)
    assert result.entries == []
    source = result.files["src/app/m.py"]
    assert "async def per_user(kind):" in source
    assert f"    await {GET}\n    await discount('none', 1)\n" in source


# -- context managers and listeners ----------------------------------------------------------------------------


@pytest.mark.parametrize(
    ("made", "given"),
    [("self.make()", "request.app.state.SessionLocal"), ("create_session(engine)", "None")],
)
def test_an_object_that_makes_its_session_where_with_enters_it(tmp_path: Path, made: str, given: str) -> None:
    """A unit of work opens and closes its session there: the async counterparts of the two do that too."""
    unit = (
        "class Unit:\n    session: Session\n    def __init__(self, make: Callable[[], Session]):\n"
        "        self.make = make\n"
        f"    def __enter__(self):\n        self.session = {made}\n        return self\n"
        "    def __exit__(self, *_):\n        self.session.close()\n"
    )
    route = f"@router.get('/')\ndef route(request: Request):\n    with Unit({given}) as work:\n"
    source = f"from collections.abc import Callable\nfrom fastapi import Request\n{unit}{route}"
    source += "        return work.session.scalar(1)\n"
    write_files(tmp_path / "first", {"pyproject.toml": "", "src/app/m.py": IMPORTS + source})
    result, _ = convert_analysed(tmp_path / "first")
    [entry] = [one for one in result.entries if one.severity == "edit"]
    fix = "write `__aenter__` and `__aexit__` in their place, await there, and convert again, which enters the object"
    assert (entry.code, entry.fix) == ("CV030", f"{fix} with `async with`")
    corrected = result.sources[tmp_path / "first/src/app/m.py"]
    for old, new in {
        "def __enter__": "async def __aenter__",
        "def __exit__": "async def __aexit__",
        "self.session.close()": "await self.session.close()",
    }.items():
        assert corrected.count(old) == 1, old
        corrected = corrected.replace(old, new)
    again = convert_files(tmp_path / "again", {"pyproject.toml": "", "src/app/m.py": corrected})
    assert [one for one in again.entries if one.severity == "edit"] == []
    assert f"    async with Unit({given}) as work:\n        return await work.session" in again.files["src/app/m.py"]


def test_an_object_that_with_enters(tmp_path: Path) -> None:
    """Its methods have async counterparts, which is what there is to write."""
    unit = (
        "class Unit:\n    def __init__(self, session: Session):\n        self.session = session\n"
        "    def __enter__(self):\n        return self\n    def __exit__(self, *_):\n        self.session.commit()\n"
    )
    route = "@router.get('/')\ndef route(session: Session):\n    with Unit(session) as work:\n        print(work)\n"
    result = convert_(tmp_path / "first", f"{unit}{route}")
    [entry] = result.entries
    fix = "write `__aenter__` and `__aexit__` in their place, await there, and convert again, which enters the object"
    assert (entry.code, entry.fix) == ("CV030", f"{fix} with `async with`")
    corrected = result.files["src/app/m.py"].removeprefix(IMPORTS)
    corrected = corrected.replace("def __enter__", "async def __aenter__").replace(
        "def __exit__", "async def __aexit__"
    )
    corrected = corrected.replace("self.session.commit()", "await self.session.commit()")
    again = convert_(tmp_path / "again", corrected)
    assert again.entries == []
    assert (
        "async def route(session: AsyncSession):\n    async with Unit(session) as work:" in again.files["src/app/m.py"]
    )


def test_a_listener_on_a_session_factory(tmp_path: Path) -> None:
    """All sessions may be meant, and the class hears them all."""
    source = "@router.get('/')\ndef route(app):\n    event.listen(app.state.SessionLocal, 'after_commit', made)\n"
    [entry] = convert_(tmp_path / "first", source).entries
    assert entry.code == "CV072"
    assert "listen on the class `sqlalchemy.orm.Session`, which hears every session" in (entry.fix or "")
    corrected = source.replace("app.state.SessionLocal", "Session")
    assert convert_(tmp_path / "again", corrected).entries == []
