"""Tests for the rewrites that are found by a pattern: listeners, held context managers, sync sessions, branches."""

from pathlib import Path
from unittest.mock import Mock

import pytest
from kwik_migrate.convert import analysis, findings
from kwik_migrate.convert.flow import Flow

from .conftest import analyse_, convert_snippet, write_files
from .snippets import Project, blocked, convert_files

HEADER = (
    "import asyncio\nimport inspect\nfrom functools import partial\nimport anyio\nfrom sqlalchemy import event\n"
    "from sqlalchemy.ext.asyncio import AsyncSession\nfrom sqlalchemy.orm import Session\n"
    "from app.common import load\nfrom vendor import f\n"
)
SPECIAL = [
    (
        "async def h(ctx):\n    return await anyio.to_thread.run_sync(partial(load, ctx, 1))\n",
        "async def h(ctx):\n    return await load(ctx, 1)\n",
    ),
    (
        "async def h(ctx):\n    return await asyncio.to_thread(load, ctx)\n",
        "async def h(ctx):\n    return await load(ctx)\n",
    ),
    (
        "async def h(session: AsyncSession):\n    with session.begin_nested():\n        pass\n",
        "async def h(session: AsyncSession):\n    async with session.begin_nested():\n        pass\n",
    ),
    (
        "def install(session: AsyncSession):\n    event.listen(session, 'before_flush', f)\n",
        "def install(session: AsyncSession):\n    event.listen(session.sync_session, 'before_flush', f)\n",
    ),
]


@pytest.mark.parametrize(("body", "expected_body"), SPECIAL)
def test_rewrite(body: str, expected_body: str) -> None:
    """Threads, context managers and listeners of an async session get their form of 2.0."""
    assert convert_snippet(HEADER, body).body == expected_body
    assert convert_snippet(HEADER, expected_body).body == expected_body


REPORTED = [
    ("CV024", "def h(ctx, engine):\n    load(ctx)\n    with Session(engine) as s:\n        s.add(1)\n"),
    ("CV025", "async def h(session: AsyncSession):\n    session.bulk_save_objects([])\n"),
    ("CV032", "async def h(session: AsyncSession):\n    with (t := session.begin()):\n        print(t)\n"),
    ("CV033", "async def h(ctx):\n    if inspect.iscoroutinefunction(load):\n        print(ctx)\n"),
    ("CV072", 'def h(session: AsyncSession):\n    event.listen(session, "after_commit", f)\n'),
]


@pytest.mark.parametrize(("code", "body"), REPORTED)
def test_reported(code: str, body: str) -> None:
    """What has to be changed by hand is one entry."""
    result = convert_snippet(HEADER, body)
    assert [found for found in result.codes if found != "CV001"] == [code]
    if code == "CV072":  # what takes its place is another function
        assert result.body == body


MODULE = (
    "from contextlib import AsyncExitStack, ExitStack, closing\nfrom kwik.crud import Context\n"
    "from kwik.database import async_session_scope, create_engine, create_session, create_session_factory\n"
    "from kwik.database import after_commit, session_scope\n"
    "from kwik.dependencies import Session as Db\nfrom sqlalchemy import Engine, create_engine as plain, event\n"
    "from sqlalchemy.ext.asyncio import AsyncEngine, AsyncSession\nfrom sqlalchemy.orm import Session, sessionmaker\n"
    "from vendor import made, x\nengine = create_engine(1)\nfactory = create_session_factory(engine)\n"
    "old = plain('x')\nmaker = sessionmaker(old)\nAFTER = 'after_commit'\nclass Own(Session): ...\n"
    "class Book: ...\ndef used():\n    with factory() as s:\n        s.scalar(1)\n"
)
"""A module whose engine and session factory become async, next to an engine and a factory that stay sync."""
BEFORE = "def h(session: Session, db: Db, ctx: Context, name):\n    session.flush()\n    "
AFTER = "async def h(session: AsyncSession, db: Db, ctx: Context, name):\n    await session.flush()\n    "


def converted(tmp_path: Path, body: str, **files: str) -> tuple[str, list[tuple[str, str]]]:
    """Convert a function that has sessions; return its body, and each entry with the source at its line."""
    others = {f"src/app/{name}.py": text for name, text in files.items()}
    source = f"{MODULE}{BEFORE}{body}\n"
    project = convert_files(tmp_path, {"src/app/m.py": source, **others})
    return project.files["src/app/m.py"].partition(AFTER)[2].removesuffix("\n"), found(project, source, others)


def found(project: Project, source: str, others: dict[str, str]) -> list[tuple[str, str]]:
    """Return the code of each entry with the line of the source it is at."""
    texts = {"m.py": source} | {Path(name).name: text for name, text in others.items()}
    return [(entry.code, texts[entry.path.name].splitlines()[entry.line - 1].strip()) for entry in project.entries]


LISTENERS = [
    # a parameter that becomes an async session, one of kwik's dependency, what a context has, and what is made here
    ("event.listen(session, 'before_flush', x)", "event.listen(session.sync_session, 'before_flush', x)"),
    ("event.listen(db, 'before_flush', x)", "event.listen(db.sync_session, 'before_flush', x)"),
    ("event.listen(ctx.session, 'x', x)", "event.listen(ctx.session.sync_session, 'x', x)"),
    ("s = factory()\n    event.listen(s, 'x', x)", "s = factory()\n    event.listen(s.sync_session, 'x', x)"),
    ("event.listen(session or db, 'x', x)", "event.listen((session or db).sync_session, 'x', x)"),
    # an engine, a connection
    ("event.listen(engine, 'connect', x)", "event.listen(engine.sync_engine, 'connect', x)"),
    (
        "with engine.connect() as c:\n        event.listen(c, 'x', x)",
        "async with engine.connect() as c:\n        event.listen(c.sync_connection, 'x', x)",
    ),
    # every function that takes the target, by its place or its name
    (
        "event.listen(fn=x, identifier='x', target=session, once=True)",
        "event.listen(fn=x, identifier='x', target=session.sync_session, once=True)",
    ),
    ("event.remove(session, 'x', x)", "event.remove(session.sync_session, 'x', x)"),
    ("return event.contains(session, 'x', x)", "return event.contains(session.sync_session, 'x', x)"),
    (
        "@event.listens_for(session, 'x')\n    def on(s):\n        event.listen(s, 'after_commit', x)",
        "@event.listens_for(session.sync_session, 'x')\n    def on(s):\n        event.listen(s, 'after_commit', x)",
    ),
    ("event.listen((session or db), 'x', x)", "event.listen((session or db).sync_session, 'x', x)"),
    # nothing says which event it is: the listener works as it did
    ("event.listen(session, name, x)", "event.listen(session.sync_session, name, x)"),
    (
        "one = 'x'\n    one = one\n    event.listen(session, one, x)",
        "one = 'x'\n    one = one\n    event.listen(session.sync_session, one, x)",
    ),
]
UNCHANGED_LISTENERS = [
    # the events of the classes, and of what is inside an async object, are those of the sync ones
    "event.listen(Session, 'after_commit', x)",
    "event.listen(Engine, 'connect', x)",
    "event.listen(session.sync_session, 'after_commit', x)",
    "event.listen(session.get_bind(), 'x', x)",
    "event.listen(engine.pool, 'checkout', x)",
    # what stays sync, and what is something else or not known
    "event.listen(old, 'connect', x)",
    "event.listen(maker, 'after_commit', x)",
    "event.listen(made.bind, 'x', x)",
    "s = create_session(name)\n    event.listen(s, 'after_commit', x)",
    "event.listen(Own, 'before_flush', x)",
    "event.listen(Book, 'after_commit', x)",
    "event.listen(name, 'after_commit', x)",
    "event.listen(*name)",
    "made.listen(session, 'x', x)",
    "session.run_sync(lambda session: event.listen(session, 'after_commit', x))",
]


@pytest.mark.parametrize(("body", "expected"), LISTENERS)
def test_listeners(tmp_path: Path, body: str, expected: str) -> None:
    """A listener is put on the sync object inside the async one, which has the events."""
    assert converted(tmp_path, body) == (expected, [])


@pytest.mark.parametrize("body", UNCHANGED_LISTENERS)
def test_other_listeners(tmp_path: Path, body: str) -> None:
    """A listener on a class, or on what is no async object, still works."""
    result, entries = converted(tmp_path, body)
    assert (result.replace("await session.run_sync", "session.run_sync"), entries) == (body, [])


def test_listeners_of_modules_and_classes(tmp_path: Path) -> None:
    """The engine of a module has its listeners there, and an object those of the session it is given."""
    cls = (
        "class Audit:\n    def __init__(self, session: Session):\n        self.session = session\n"
        "        event.listen(session, 'x', x)\n    def on(self):\n        event.listen(self.session, 'x', x)\n"
    )
    source = f"{MODULE}@event.listens_for(engine, 'connect')\ndef on(c, r): ...\n{cls}{BEFORE}Audit(session).on()\n"
    result = convert_files(tmp_path, {"src/app/m.py": source})
    for listener in ("listens_for(engine.sync_engine,", "(session.sync_session,", "(self.session.sync_session,"):
        assert listener in result.files["src/app/m.py"]
    assert result.entries == []


HELPERS = (
    "from sqlalchemy import Engine, event\nfrom sqlalchemy.orm import Session, sessionmaker\nfrom vendor import x\n"
)
"""The imports of a module of helpers, which only the code in sight calls."""
INSTALLED = [
    # what every caller gives is async, whatever the helper says of it
    ("def go(s):\n    {}", "go(session)\n    go(ctx.session)", "s", "'before_flush'", "sync_session"),
    ("def go(s: Session):\n    {}", "go(session)", "s", "'before_flush'", "sync_session"),
    ("def go(e: Engine):\n    {}", "go(engine)", "e", "'connect'", "sync_engine"),
    ("def put(e):\n    {}def go(e: Engine):\n    put(e)\n", "go(engine)", "e", "'connect'", "sync_engine"),
    (
        "class go:\n    def __init__(self, e):\n        self.e = e\n    def on(self):\n        {}",
        "go(engine).on()",
        "self.e",
        "'connect'",
        "sync_engine",
    ),
    ("def go(*all_):\n    for s in all_:\n        {}", "go(session, db)", "s", "'before_flush'", "sync_session"),
    ("def go(s):\n    {}", "go(engine.connect())", "s", "'begin'", "sync_connection"),
]


def with_helper(tmp_path: Path, helper: str, body: str) -> tuple[str, list[tuple[str, str]]]:
    """Convert a function that calls a helper ``go`` of another module; return that module, and the entries."""
    others = {"src/app/helpers.py": f"{HELPERS}{helper}"}
    source = f"{MODULE}from app.helpers import go\n{BEFORE}{body}\n"
    project = convert_files(tmp_path, {"src/app/m.py": source, **others})
    return project.files["src/app/helpers.py"], found(project, source, others)


@pytest.mark.parametrize(("helper", "body", "target", "event", "member"), INSTALLED)
def test_listeners_of_helpers(  # noqa: PLR0913
    *, tmp_path: Path, helper: str, body: str, target: str, event: str, member: str
) -> None:
    """A listener is where the analysis says that its target is async, also when only the callers show it."""
    result, entries = with_helper(tmp_path, helper.format(f"event.listen({target}, {event}, x)\n"), body)
    assert f"event.listen({target}.{member}, {event}, x)" in result
    assert entries == []


@pytest.mark.parametrize(
    ("helper", "body", "code"),
    [
        # for the end of a commit, kwik has a function when the session is always async
        ("def go(s):\n    event.listen(s, 'after_commit', x)\n", "go(session)", "CV072"),
        ("def go(s: Session):\n    event.listen(s, 'after_commit', x)\n", "go(session)", "CV072"),
        # a target that may be a sync one too has a listener that is right for both, for any event
        (
            "def go(s):\n    event.listen(s, 'after_commit', x)\ndef main(old):\n    go(Session(old))\n",
            "go(session)",
            "CV030",
        ),
        ("def go(e: Engine):\n    event.listen(e, 'connect', x)\n", "go(engine)\n    go(old)", "CV030"),
        ("def go(f):\n    event.listen(f, 'before_flush', x)\n", "go(factory)", "CV030"),
        ("def go(s):\n    bind = s.bind\n    event.listen(bind, 'connect', x)\n", "go(session)", "CV030"),
        ("def go(s: Session):\n    event.listen(s.bind, 'connect', x)\n", "go(session)", "CV030"),
    ],
)
def test_listeners_of_helpers_that_are_left(tmp_path: Path, helper: str, body: str, code: str) -> None:
    """One entry, at the call of the listener, says what to do."""
    listener = next(line.strip() for line in helper.splitlines() if "event.listen(" in line)
    result, entries = with_helper(tmp_path, helper, body)
    assert listener in result
    assert entries == [(code, listener)]


@pytest.mark.parametrize(
    ("others", "test", "codes"),
    [
        ("", "", []),
        # nothing in sight calls it, so its session may be a sync one
        ("def job(s: Session):\n    go(s)\n", "", ["CV030"]),
        ("def job(s):\n    go(s)\n", "", ["CV030"]),
        ("def main(old):\n    go(Session(old))\n", "", ["CV030"]),
        ("", "def test_it(sync_session):\n    go(sync_session)\n", ["CV030"]),
        ("", "def test_it():\n    go(Session(create_engine('x')))\n", ["CV030"]),
    ],
)
def test_listeners_below_a_function_with_an_annotation(
    tmp_path: Path, others: str, test: str, codes: list[str]
) -> None:
    """The helper gets what a function is given, whose annotation says after the first run that it is async."""
    put = "def put(s):\n    event.listen(s, 'before_flush', x)\n"
    helpers = f"{HELPERS}{put}def go(s: Session):\n    put(s)\n{others}"
    imports = "from sqlalchemy import create_engine\nfrom sqlalchemy.orm import Session\nfrom app.helpers import go\n"
    source = f"{MODULE}from app.helpers import go\n{BEFORE}go(session)\n"
    files = {"src/app/m.py": source, "src/app/helpers.py": helpers, "tests/test_it.py": f"{imports}{test}"}
    project = convert_files(tmp_path, files)
    assert project.codes == convert_files(tmp_path, {}).codes == codes
    assert ("event.listen(s.sync_session," in project.files["src/app/helpers.py"]) == (not codes)


def test_code_on_the_sync_side_of_a_shared_engine(tmp_path: Path) -> None:
    """A script, a task and a migration get an engine of their own, so what they do with the shared one is left."""
    lines = "event.listen(engine, 'connect', print)\n{0}event.listen(factory, 'x', print)\n{0}factory.begin()\n"
    imports = (
        "from sqlalchemy import Connection, event\nfrom celery import shared_task\nfrom app.m import engine, factory\n"
    )
    task = "@shared_task\ndef run():\n    with factory() as s:\n        s.scalar(1)\n    " + lines.format("    ")
    files = {
        "pyproject.toml": '[tool.kwik-migrate]\nasync_roots = ["app.m"]\nkeep_sync = ["app.script"]\n',
        "src/app/m.py": MODULE,
        "src/app/script.py": f"{imports}{lines.format('')}def main():\n    {lines.format('    ')}",
        "src/app/jobs.py": f"{imports}{task}def moved(c: Connection):\n    {lines.format('    ')}",
    }
    project = convert_files(tmp_path, files)
    assert "async def used" in project.files["src/app/m.py"]
    assert {name: project.files[name] for name in ("src/app/script.py", "src/app/jobs.py")} == {
        name: files[name] for name in ("src/app/script.py", "src/app/jobs.py")
    }
    codes = {path: [entry.code for entry in project.entries if entry.path.name == path] for path in ("jobs.py", "m.py")}
    assert codes == {"jobs.py": ["CV042"], "m.py": []}
    assert set(project.codes) == {"CV020", "CV042"}


def test_listeners_of_code_that_stays_sync(tmp_path: Path) -> None:
    """A script that is kept sync has a sync session: there is nothing to say of its functions, or of what is there."""
    source = (
        "from sqlalchemy import create_engine, event\nfrom sqlalchemy.orm import Session\n"
        "def install(session: Session):\n    event.listen(session, 'after_commit', print)\n    session.begin_nested()\n"
        "    session.bulk_save_objects([])\n"
        "def main():\n    with Session(create_engine('x')) as s:\n        install(s)\n"
    )
    settings = '[tool.kwik-migrate]\nkeep_sync = ["app.m"]\n'
    project = convert_files(tmp_path, {"pyproject.toml": settings, "src/app/m.py": source})
    assert project.result.sources == {}
    assert project.entries == []


LEFT = [
    # listeners for the end of a transaction: kwik has a function for what they are for
    ("event.listen(session, 'after_commit', x)", ["CV072"]),
    ("event.listen(ctx.session, 'after_transaction_end', x)", ["CV072"]),
    ("event.listen(factory, 'after_commit', x)", ["CV072"]),
    ("event.remove(db, 'after_commit', x)", ["CV072"]),
    ("event.listen(session, AFTER, x)", ["CV072"]),
    ("for one in ('after_rollback', 'after_commit'):\n        event.listen(session, one, x)", ["CV072"]),
    ("event.listen(session, 'after_commit' if name else 'x', x)", ["CV072"]),
    ("for one in {'x', 'after_commit'}:\n        event.listen(session, one, x)", ["CV072"]),
    ("for one in {'after_commit': made}:\n        event.listen(session, one, x)", ["CV072"]),
    ("all = {'a': 'after_commit'}\n    event.listen(session, all[name], x)", ["CV072"]),
    ("for one in {'after_commit': _ for _ in name}:\n        event.listen(session, one, x)", ["CV072"]),
    ("all = {one: 'after_commit' for one in name}\n    event.listen(session, all[name], x)", ["CV072"]),
    ("for one in ('after_commit' for _ in name):\n        event.listen(session, one, x)", ["CV072"]),
    ("for one in {'after_commit' for _ in name}:\n        event.listen(session, one, x)", ["CV072"]),
    ("def on(s: AsyncSession, one='after_commit'):\n        event.listen(s, one, x)\n    on(session)", ["CV072"]),
    # SQLAlchemy has no events for the async classes and session factories, and none on what ``bind`` gives
    ("event.listen(factory, 'before_flush', x)", ["CV030"]),
    ("event.listen(AsyncSession, 'before_flush', x)", ["CV030"]),
    ("event.listen(AsyncEngine, 'connect', x)", ["CV030"]),
    ("event.listen(session.bind, 'x', x)", ["CV030"]),
    # an async context manager that no ``with`` enters
    ("with (t := session.begin()):\n        print(t)", ["CV032"]),
    ("with session.begin() if name else made():\n        print()", ["CV032"]),
    # one ``async with`` enters whichever it is; another context manager has a new name, and one may be started
    ("with session.begin_nested() if name else session.begin():\n        print()", ["CV032"]),
    ("with (t := session.begin() if name else (made() or db.begin())), made():\n        print(t)", ["CV032"]),
    ("with session.begin() if name else engine.begin():\n        print()", ["CV032"]),
    ("with session.begin() if name else session_scope(session=db):\n        print()", ["CV032", "CV032"]),
    ("with session.begin() if name else made(), session.begin_nested() or name:\n        print()", ["CV032", "CV032"]),
    ("with (t := session.begin()) if name else session.begin_nested():\n        await t", ["CV032"]),
    ("with (t := session.begin()):\n        made(t)", ["CV032"]),
    ("with ExitStack() as stack:\n        stack.enter_context(session.begin())", ["CV032"]),
    ("with ExitStack() as stack:\n        t = session.begin()\n        stack.enter_context(t)", ["CV032"]),
    ("with ExitStack() as stack:\n        c = stack.enter_context(engine.connect())\n        print(c)", ["CV032"]),
    ("c = engine.connect()\n    c.__enter__()", ["CV032"]),
    ("name.tx = session.begin()\n    name.tx.commit()\n    async with made() as tx, tx:\n        pass", ["CV032"]),
    ("t = engine.begin()", ["CV032"]),
    ("t = factory.begin()", ["CV032"]),
    ("t = session_scope(session=session)", ["CV032"]),
    ("t = async_session_scope(session=session)", ["CV032"]),
    ("with closing(session) as s:\n        print(s)", ["CV032"]),
    ("with closing(maker) as s:\n        print(s)", []),
    # a method that only the sync session has
    ("session.bulk_save_objects([])", ["CV025"]),
    ("ctx.session.prepare()", ["CV025"]),
    ("session.query(1)", ["CV039"]),
    # a sync session, by whatever makes it, once for each block
    ("with Session(old) as s:\n        s.scalar(1)", ["CV024"]),
    ("with maker() as s, maker() as t:\n        s.scalar(1)", ["CV024"]),
    ("with maker.begin() as s:\n        s.scalar(1)", ["CV024"]),
    ("with sessionmaker(name)() as s:\n        s.scalar(1)", ["CV024"]),
    ("with Own(old) as s, s.begin():\n        s.scalar(1)", ["CV024"]),
    ("with create_session(old) as s:\n        s.scalar(1)", ["CV024"]),
    ("s = maker()", ["CV024"]),
    ("sorted(name, key=lambda one: made(Session(old), one))", ["CV024"]),
    ("s = maker\n    t = sessionmaker(old)", []),
    ("one: 'list[Session(old)]' = []\n    print(one)", []),
    ("[(maker(), factory.begin()) for maker, factory in name]", []),
]


@pytest.mark.parametrize(("body", "expected"), LEFT)
def test_left_for_the_author(tmp_path: Path, body: str, expected: list[str]) -> None:
    """What is not certain, or has another form in 2.0, stays as it is and is one entry."""
    result, entries = converted(tmp_path, body)
    assert result == body
    assert [code for code, _ in entries] == expected


STARTED = [
    "async with session.begin() as t:\n        await t.rollback()",
    "t = await session.begin()\n    await t.rollback()",
    "t = session.begin()\n    async with t:\n        pass",
    "t = session.begin()\n    await t",
    "t = session.begin()\n    await t.start()",
    "await session.begin().__aenter__()",
    # through what is between the call and the ``with``
    "async with (t := session.begin()):\n        await t.rollback()",
    "async with (session.begin_nested() if name else session.begin()):\n        pass",
    "async with made() if name else session.begin():\n        pass",
    "async with name or (made and session.begin()):\n        pass",
    "t = session.begin() if name else None\n    u = t\n    async with u:\n        pass",
    # out of an attribute or an item, by its name
    "name.tx = session.begin()\n    async with name.tx:\n        pass",
    "name.tx: object = session.begin()\n    await name.tx",
    "t = {}\n    t[name] = session.begin()\n    async with t[name]:\n        pass",
    "t = {'a': (session.begin(), 1)}\n    async with t['a'][0]:\n        pass",
    "name.all[1]['a'] = session.begin()\n    async with name.all[1]['a']:\n        pass",
    "for t in [session.begin() for _ in name]:\n        async with t:\n            pass",
    # by what gets it, or perhaps by it
    "await entered(session.begin())",
    "t = session.begin()\n    await entered(tx=t)",
    "await entered(*[session.begin()])",
    "await Entered(session.begin()).go()",
    "await each(1, session.begin())",
    "t = lambda: session.begin()\n    async with t():\n        pass",
    "with made.tx:\n        name.tx = session.begin()\n    made(name.tx)",
    "await made(session.begin())",
    "made.append(lambda: session.begin())",
    "t = list([session.begin()])\n    made(t)",
    "async with AsyncExitStack() as stack:\n        await stack.enter_async_context(session.begin())",
    "c = await engine.connect()\n    await c.close()",
    "c = engine.connect()\n    async with c:\n        pass",
    "c = old.connect()\n    with c:\n        t = c.begin()",
    "async with begun(session):\n        pass",
    "session.sync_session.begin()",
    # by hand, or by a stack that gets it from a variable, also with the session of kwik
    "t = db.begin()\n    await t.start()\n    await t.commit()",
    "t = ctx.session.begin()\n    await t.__aenter__()\n    await t.commit()",
    "stack = AsyncExitStack()\n    t = ctx.session.begin()\n    await stack.enter_async_context(t)",
    "stack = AsyncExitStack()\n    t = db.begin()\n    await stack.enter_async_context(t if name else made())",
    "stack = AsyncExitStack()\n    await stack.enter_async_context(engine.connect() if name else engine.connect())",
    "t = db.begin()\n    await (t if name else db.begin()).start()",
    "t = db.begin_nested()\n    async def go():\n        await t.start()\n    await go()",
    "stack = AsyncExitStack()\n    c = engine.connect()\n    await stack.enter_async_context(c)",
    "c = engine.connect()\n    await c.start()\n    await c.scalar(1)",
    "await engine.connect().start()",
    # what the entries advise, carried out
    "event.listen(session.sync_session, 'after_transaction_end', x)",
    "after_commit(session, x, 1)",
    "async with engine.connect() as c:\n        print(c)",
    "t = begun(session)\n    await t\n    await t.rollback()",
    # what ends it is awaited too, or may be
    "t = await session.begin()\n    await (t.commit() if name else t.rollback())",
    "t = await session.begin()\n    end = t.commit()\n    await end",
    pytest.param(
        "t = await session.begin()\n    await made(t.commit())",
        marks=pytest.mark.xfail(
            strict=True, reason="the analysis awaits a coroutine that other code gets and may await"
        ),
    ),
    "await (await session.connection()).run_sync(lambda sync: sync.detach())",
    "transaction = await (await session.connection()).begin_nested()\n    await transaction.rollback()",
]


AWAITED = [
    # what no ``with`` enters is begun by ``await``, and nothing is left to say of it
    ("print(session.begin())", "print(await session.begin())"),
    ("t = [session.begin()]\n    print(t[0])", "t = [await session.begin()]\n    print(t[0])"),
    ("db.begin().rollback()", "await (await db.begin()).rollback()"),
    (
        "t = {name: session.begin()}\n    made(t)\n    t[name].commit()",
        "t = {name: await session.begin()}\n    made(t)\n    await t[name].commit()",
    ),
    ("t = session.begin()\n    t.rollback()", "t = await session.begin()\n    await t.rollback()"),
    ("session.begin_nested()", "await session.begin_nested()"),
    (
        "t = session.begin()\n    made(t)\n    end = t.commit()\n    print(end)",
        "t = await session.begin()\n    made(t)\n    end = await t.commit()\n    print(end)",
    ),
    (
        "t = session.connection().begin_nested()\n    made(t)\n    t.close()",
        "t = await (await session.connection()).begin_nested()\n    made(t)\n    await t.close()",
    ),
    # a method of that name of what a coroutine gives starts no transaction
    ("job = session.get(x, 1)\n    job.start()", "job = await session.get(x, 1)\n    job.start()"),
    (
        "job = session.get(x, 1)\n    made.enter_async_context(job)",
        "job = await session.get(x, 1)\n    made.enter_async_context(job)",
    ),
]


@pytest.mark.parametrize(("body", "expected"), AWAITED)
def test_transactions_that_the_analysis_awaits(tmp_path: Path, body: str, expected: str) -> None:
    """A transaction in a variable that no ``with`` enters is awaited, with what ends it, and has no entry."""
    assert converted(tmp_path, body) == (expected, [])


@pytest.mark.parametrize("body", STARTED)
def test_started_transactions(tmp_path: Path, body: str) -> None:
    """A transaction that is started in one of the ways of 2.0, or may be, has no entry, and neither has a sync one."""
    begun = "def begun(s: AsyncSession):\n    return s.begin()\n" if "begun" in body else ""
    others = (
        "class Entered:\n    def __init__(self, tx):\n        self.given = tx\n    async def go(self):\n"
        "        async with self.given:\n            pass\n"
        "async def entered(tx, *others):\n    await started(tx)\nasync def started(tx):\n    await tx\n"
        "async def each(*all_tx):\n    for tx in all_tx:\n        await tx\n"
    )
    source = f"{MODULE}from app.helpers import Entered, each, entered\n{begun}{AFTER}{body}\n"
    project = convert_files(tmp_path, {"src/app/m.py": source, "src/app/helpers.py": others})
    assert project.files["src/app/m.py"].partition(AFTER)[2] == f"{body}\n"
    assert project.entries == []


@pytest.mark.parametrize(
    ("body", "expected", "codes"),
    [
        (
            "c = engine.connect()\n    with c as d:\n        d.scalar(1)",
            "c = engine.connect()\n    async with c as d:\n        await d.scalar(1)",
            [],
        ),
        (
            "c = engine.connect()\n    with c:\n        pass\n    with c:\n        pass",
            "c = engine.connect()\n    async with c:\n        pass\n    async with c:\n        pass",
            [],
        ),
        (
            "with (c := engine.connect()):\n        c.scalar(1)",
            "async with (c := engine.connect()):\n        await c.scalar(1)",
            [],
        ),
        # what is open by then cannot be entered
        (
            "c = engine.connect()\n    c.scalar(1)\n    with c:\n        pass",
            "c = await engine.connect()\n    await c.scalar(1)\n    with c:\n        pass",
            ["CV022"],
        ),
        ("c = engine.connect()\n    c.close()", "c = await engine.connect()\n    await c.close()", []),
    ],
)
def test_a_connection_in_a_variable(tmp_path: Path, body: str, expected: str, codes: list[str]) -> None:
    """What a ``with`` enters later is opened there; any other is awaited where it is made, and is open then."""
    result, entries = converted(tmp_path / "first", body)
    assert result == expected
    assert [code for code, _ in entries] == codes
    source = f"{MODULE}{AFTER}{expected}\n"
    assert convert_files(tmp_path / "again", {"src/app/m.py": source}).codes == codes


TWO_PHASE = [
    (
        "with c.begin_twophase() as t:\n        t.prepare()",
        "async with c.begin_twophase() as t:\n        await t.prepare()",
        [],
    ),
    (
        "t = c.begin_twophase()\n    t.prepare()\n    t.commit()",
        "t = await c.begin_twophase()\n    await t.prepare()\n    await t.commit()",
        [],
    ),
    ("c.begin_twophase(1)\n    c.scalar(1)", "await c.begin_twophase(1)\n    await c.scalar(1)", []),
    # nothing starts it, as for the other transactions
    (
        "t = c.begin_twophase()\n    with t:\n        t.prepare()",
        "t = c.begin_twophase()\n    with t:\n        await t.prepare()",
        ["CV032"],
    ),
    (
        "ctx.t = c.begin_twophase()\n    ctx.t.prepare()\n    ctx.t.commit()",
        "ctx.t = c.begin_twophase()\n    ctx.t.prepare()\n    ctx.t.commit()",
        ["CV032"],
    ),
]


@pytest.mark.parametrize(("body", "expected", "codes"), TWO_PHASE)
def test_a_transaction_in_two_phases(tmp_path: Path, body: str, expected: str, codes: list[str]) -> None:
    """It is entered, or awaited with what is called on it, like the other transactions of a connection."""
    header = f"{MODULE}def h(ctx: Context):\n    c = ctx.session.connection()\n    "
    after = "async def h(ctx: Context):\n    c = await ctx.session.connection()\n    "
    project = convert_files(tmp_path, {"src/app/m.py": f"{header}{body}\n"})
    assert project.files["src/app/m.py"].partition(after)[2] == f"{expected}\n"
    assert project.codes == codes


ENTERED_BY_CALLERS = [
    ("def begun(s: Db):\n    t = s.begin()\n    return t\n", "async with begun(db):"),
    ("async def begun(s: Db):\n    t = s.begin()\n    return t\n", "async with await begun(db):"),
    ("def begun(s: Db, x):\n    t = s.begin_nested()\n    return t if x else s.begin()\n", "async with begun(db, 1):"),
    ("def begun(c: Context):\n    t = c.session.begin()\n    return t, 1\n", "async with begun(ctx)[0]:"),
    ("def begun(c: Context):\n    t = c.session.begin()\n    return t\n", "t = begun(ctx)\n    async with t:"),
]


@pytest.mark.parametrize(("helper", "enters"), ENTERED_BY_CALLERS)
def test_a_transaction_that_the_caller_enters(tmp_path: Path, helper: str, enters: str) -> None:
    """What the entry for a returned transaction asks for stays as it is, whatever gives the session."""
    source = f"{MODULE}{helper}{AFTER}{enters}\n        await db.flush()\n"
    project = convert_files(tmp_path, {"src/app/m.py": source})
    assert project.files["src/app/m.py"].endswith(source.removeprefix(MODULE))
    assert project.codes == []


OPENED = "def opened():\n    return engine.connect()\n"
BEGUN_IN = "def begun(s: Session):\n    t = s.begin()\n    return t\n"
STARTED_BEFORE = [
    # a ``with`` opens the connection where that is all that is done with it before
    ("", "with (c := engine.connect()):\n        print(c)", []),
    (OPENED, "with opened() as c:\n        c.scalar(1)", []),
    ("", "with engine.connect() as c, c.begin():\n        pass", []),
    # and begins the transaction that a function keeps in a variable
    (BEGUN_IN, "with begun(session):\n        session.flush()", ["s.begin()"]),
    (BEGUN_IN.replace("begin()", "begin_nested()"), "with begun(session):\n        pass", ["s.begin_nested()"]),
    (BEGUN_IN, "t = begun(session)\n    t.commit()", []),
]


@pytest.mark.parametrize(("helper", "body", "made"), STARTED_BEFORE)
def test_what_is_started_before_a_with_enters_it(tmp_path: Path, helper: str, body: str, made: list[str]) -> None:
    """It raises there, in this run and in the next one, and has one entry where it is made."""
    project = convert_files(tmp_path, {"src/app/m.py": f"{MODULE}{helper}{BEFORE}{body}\n"})
    assert [(entry.code, entry.message.split("`")[3]) for entry in project.entries] == [("CV032", one) for one in made]
    again = convert_files(tmp_path / "again", project.files)
    assert [entry.code for entry in again.entries] == ["CV032"] * len(made)


CONNECTS = "c = await session.connection()\n    "


@pytest.mark.parametrize(
    ("body", "codes"),
    [
        ("t = await session.begin()\n    async with t:\n        pass", ["CV032"]),
        ("async with await session.begin():\n        pass", ["CV032"]),
        ("async with await engine.connect() as c:\n        print(c)", ["CV032"]),
        ("async with await session.begin_nested():\n        pass", []),
        ("t = await session.begin_nested()\n    async with t:\n        pass", []),  # begins another savepoint
        ("t = session.begin()\n    async with t:\n        pass", []),
        (f"{CONNECTS}t = await c.begin_twophase()\n    async with t:\n        pass", ["CV032"]),
        (f"{CONNECTS}t = await c.begin_twophase()\n    await t.prepare()\n    await t.commit()", []),
        (f"{CONNECTS}async with c.begin_twophase() as t:\n        await t.prepare()", []),
        (f"{CONNECTS}t = c.begin_twophase()\n    await t.start()\n    await t.close()", []),
    ],
)
def test_transactions_of_kwik_2_that_are_started_before(tmp_path: Path, body: str, codes: list[str]) -> None:
    """``async with`` begins what it enters, which a session allows once."""
    assert convert_files(tmp_path, {"src/app/m.py": f"{MODULE}{AFTER}{body}\n"}).codes == codes


def test_a_connection_of_another_module(tmp_path: Path) -> None:
    """Nothing can await it there, which is the one entry for it."""
    source = f"{MODULE}from app.n import c\n{BEFORE}with c:\n        print()\n"
    files = {"src/app/m.py": source, "src/app/n.py": "from app.m import engine\nc = engine.connect()\n"}
    assert convert_files(tmp_path, files).codes == ["CV022"]


UNPACKED = [
    # what ends another part of the tuple does not end this one
    ("other, tx = made(), session.begin()\n    other.commit()\n    async with tx:\n        pass", 0),
    ("(a, other), tx = (1, made()), session.begin()\n    other.commit()\n    async with tx:\n        pass", 0),
    ("for other, tx in [(made(), session.begin())]:\n        other.commit()\n        await tx", 0),
    ("for other, tx in [(made(), session.begin()) for _ in name]:\n        other.commit()\n        await tx", 0),
    ("for other, tx in [*[(made(), session.begin())]]:\n        other.commit()\n        await tx", 0),
    # nor does what starts it start this one
    ("one, two = session.begin(), session.begin_nested()\n    await two\n    with one:\n        pass", 1),
    # which part it is may not be known
    ("one, *two = session.begin(), session.begin_nested()\n    await two[0]", 0),
    ("*one, two = made(), session.begin(), session.begin_nested()\n    await two", 0),
    ("one, two = *made(), session.begin(), session.begin_nested()\n    await two", 0),
    ("one, two = made(session.begin())\n    await two", 0),
]


@pytest.mark.parametrize(("body", "count"), UNPACKED)
def test_transactions_that_are_unpacked(tmp_path: Path, body: str, count: int) -> None:
    """A name has its own part of what is unpacked, by its position; the ``other`` one may be a session."""
    others = ["CV010"] if "other.commit()" in body else []
    assert convert_files(tmp_path, {"src/app/m.py": f"{MODULE}{AFTER}{body}\n"}).codes == [*others, *["CV032"] * count]


RETURNS = ("CV032", "return s.begin()")


@pytest.mark.parametrize(
    ("tx", "caller", "entries"),
    [
        ("return s.begin()", "with begun(session):\n        session.flush()", [RETURNS]),
        ("return s.begin()", "begun(session).rollback()", []),
        ("return s.begin()", "session.flush()", []),
        ("yield s.begin()", "begun(session)", []),
        ("return s.begin()", "async with begun(session):\n        pass\n    made(begun(session))", []),
    ],
)
def test_a_transaction_that_a_function_gives(tmp_path: Path, tx: str, caller: str, entries: list[object]) -> None:
    """The caller has to enter it with ``async with``; without one in sight, or for a generator, that is not known."""
    source = f"{MODULE}def begun(s: Session):\n    {tx}\n{BEFORE}{caller}\n"
    project = convert_files(tmp_path, {"src/app/m.py": source})
    assert [entry for entry in found(project, source, {}) if entry[0] == "CV032"] == entries


@pytest.mark.parametrize(("word", "codes"), [("with", ["CV032"]), ("async with", [])])
def test_a_transaction_of_a_property(tmp_path: Path, word: str, codes: list[str]) -> None:
    """It is followed from what enters the property, in whatever module that is."""
    cls = (
        "from sqlalchemy.ext.asyncio import AsyncSession\nclass Unit:\n    session: AsyncSession\n    @property\n"
        "    def tx(self):\n        return self.session.begin()\n"
    )
    source = f"from app.unit import Unit\nasync def h(unit: Unit):\n    {word} unit.tx:\n        print()\n"
    assert convert_files(tmp_path, {"src/app/m.py": source, "src/app/unit.py": cls}).codes == codes


HOLDS = "`{}` has `{}`, an async context manager, and {}calls `{}` without `await`"
UNSTARTED = "`{}` has `{}`, an async context manager, and nothing in sight starts it before {}`{}`"
ENDED = [
    # nothing awaits what ends it, which the analysis does not know to be a transaction
    ("name.t = await session.begin()\n    name.t.commit()", "session.begin()", "name.t.commit()"),
    ("name.t = session.begin()\n    made(name.t)\n    name.t.commit()", "session.begin()", "name.t.commit()"),
    ("t = engine.begin()\n    made(t)\n    t.__enter__()", "engine.begin()", "t.__enter__()"),
    ("t = engine.begin()\n    made(t)\n    made(t.__enter__())", "engine.begin()", "t.__enter__()"),
    # the first such call is the one that is named, and one that is awaited comes last
    ("t.t = await session.begin()\n    t.t.commit()\n    t.t.rollback()", "session.begin()", "t.t.commit()"),
    ("t = await session.begin()\n    t.commit()\n    x.t = t\n    x.t.rollback()", "session.begin()", "x.t.rollback()"),
    # that of a connection has a third way to end
    ("c = await engine.connect()\n    ctx.t = await c.begin()\n    ctx.t.close()", "c.begin()", "ctx.t.close()"),
]


@pytest.mark.parametrize(("body", "begins", "ends"), ENDED)
def test_a_transaction_that_ends_without_await(tmp_path: Path, body: str, begins: str, ends: str) -> None:
    """Its ``commit()`` or ``rollback()`` does nothing without ``await``, whatever starts it."""
    project = convert_files(tmp_path, {"src/app/m.py": f"{MODULE}{AFTER}{body}\n"})
    message = HOLDS.format("app.m.h", begins, "", ends)
    assert [(entry.code, entry.message) for entry in project.entries] == [("CV032", message)]


AWAITED_ENDS = [
    # something starts it, and what ends it is awaited as well
    "t = await session.begin()\n    t.commit()",
    "t = session.begin()\n    await t\n    t.commit()",
    "async with (t := session.begin()):\n        t.rollback()",
    # what gets a transaction in 1.x does not start it, so it is awaited where it is made
    "t = session.begin()\n    made(t)\n    t.commit()",
    "t = session.begin()\n    yield name, t\n    t.rollback()",
    "t = [session.begin()]\n    made(t)\n    t[0].commit()",
]


@pytest.mark.parametrize("body", AWAITED_ENDS)
def test_a_transaction_whose_end_the_analysis_awaits(tmp_path: Path, body: str) -> None:
    """There is nothing left to say of it."""
    project = convert_files(tmp_path, {"src/app/m.py": f"{MODULE}{AFTER}{body}\n"})
    assert project.entries == []
    *_, last = body.split()
    assert f"await {last}" in project.files["src/app/m.py"]


def test_a_transaction_that_the_analysis_reports(tmp_path: Path) -> None:
    """Where the analysis says that nothing can await it, or its end, there is no second entry."""
    cls = "class Unit:\n    def __init__(self, s: Session):\n        s.begin_nested()\n"
    end = "def end(t):\n    t.commit()\n"
    files = {"src/app/m.py": f"{MODULE}{cls}{end}{BEFORE}Unit(session)\n    end(session.begin())\n"}
    files["src/app/m.py"] += "async def g(session: AsyncSession):\n    t = await session.begin()\n    end(t)\n"
    write_files(tmp_path / "analysed", files | {"pyproject.toml": '[tool.kwik-migrate]\nasync_roots = ["app.m"]\n'})
    assert blocked(analyse_(tmp_path / "analysed")) == [("s.begin_nested()", "CV030"), ("t.commit()", "CV022")]
    project = convert_files(tmp_path / "converted", files)
    assert [(entry.code, entry.message.split("`")[1]) for entry in project.entries] == [
        ("CV030", "app.m.Unit.__init__"),
        ("CV022", "app.m.end"),
    ]


YIELDED = "def tx(s: Db):\n    yield s.begin()\n"
RETURNED = "def tx(s: Db):\n    return s.begin()\nasync def h(t={}):\n    {}\n"
GIVEN = [
    # a dependency, a context manager and a fixture give it to other code, which ends it
    (RETURNED.format("Depends(tx)", "t.commit()"), "return s.begin()"),
    (YIELDED + "async def h(t: Annotated[object, Depends(tx)]):\n    t.commit()\n", "yield s.begin()"),
    (f"@contextmanager\n{YIELDED}async def h(s: Db):\n    with tx(s) as t:\n        t.commit()\n", "yield s.begin()"),
    (RETURNED.format("Depends(tx)", "await t.commit()"), None),
    (RETURNED.format("Depends(tx)", "async with t:\n        pass"), None),
    (RETURNED.format("Depends()", "t.commit()"), None),
    (RETURNED.format("made(tx)", "t.commit()"), None),
]


@pytest.mark.parametrize(("source", "line"), GIVEN)
def test_a_transaction_that_other_code_ends(tmp_path: Path, source: str, line: str | None) -> None:
    """It is followed from what ends it to where it is made, also through what FastAPI and ``with`` give."""
    source = (
        "from contextlib import contextmanager\nfrom typing import Annotated\nfrom fastapi import Depends\n"
        f"from kwik.dependencies import Session as Db\nfrom vendor import made\n{source}"
    )
    project = convert_files(tmp_path, {"src/app/m.py": source})
    entries = [entry for entry in found(project, source, {}) if entry[0] == "CV032"]
    assert entries == ([] if line is None else [("CV032", line)])


def test_a_transaction_of_a_fixture(tmp_path: Path) -> None:
    """A fixture that ends it begins it with ``await``; one that only yields it leaves it to the test, which has to."""
    header = "import pytest\nfrom sqlalchemy.ext.asyncio import AsyncSession\n@pytest.fixture\n"
    fixture = f"{header}def tx(s: AsyncSession):\n    t = s.begin_nested()\n    yield t\n    t.rollback()\n"
    files = {"tests/conftest.py": fixture, "tests/test_it.py": "def test_it(tx):\n    assert tx\n"}
    project = convert_files(tmp_path / "ended", files)
    expected = "    t = await s.begin_nested()\n    yield t\n    await t.rollback()\n"
    assert (project.files["tests/conftest.py"].endswith(expected), project.entries) == (True, [])
    files["tests/conftest.py"] = f"{header}def tx(s: AsyncSession):\n    yield s.begin_nested()\n"
    files["tests/test_it.py"] += "    tx.rollback()\n"
    project = convert_files(tmp_path / "yielded", files)
    message = UNSTARTED.format(
        "tests.conftest.tx", "s.begin_nested()", "`tests.test_it.test_it` calls ", "tx.rollback()"
    )
    assert [(entry.code, entry.message) for entry in project.entries] == [("CV032", message)]


def test_a_parameter_with_the_name_of_a_fixture(tmp_path: Path) -> None:
    """What ``parametrize`` gives is another object, and nothing says that it is the transaction."""
    test = (
        "import pytest\nfrom sqlalchemy.ext.asyncio import AsyncSession\nfrom vendor import made\n"
        "@pytest.fixture\ndef tx(s: AsyncSession):\n    yield s.begin_nested()\n"
        "@pytest.mark.parametrize('tx', [made()])\ndef test_it(tx):\n    tx.commit()\n"
    )
    assert convert_files(tmp_path, {"tests/test_it.py": test}).codes == ["CV010"]


UNIT = (
    "from sqlalchemy.ext.asyncio import AsyncSession\nclass Base:\n    def begun(self):\n        raise TypeError\n"
    "class Unit(Base):\n    def __init__(self, s: AsyncSession):\n        self.s = s\n"
    "    def begun(self):\n        return self.s.begin()\n"
)
WITHOUT_A_TYPE = [
    # what ends the transaction says that it is one, whatever gives it
    ("t = x.begun()\n    t.commit()", ["CV010"]),
    ("t = x.begun()\n    made(t)\n    t.rollback()", ["CV010"]),
    ("x.l.append(x.s.begin())\n    x.l[0].commit()", ["CV010"]),
    # and nothing does so of what a ``with`` enters
    ("with x.begun():\n        pass", []),
    ("with base.begun():\n        pass", []),
    ("async with x.begun():\n        pass", []),
    ("t = x.begun()\n    async with t:\n        await t.rollback()", []),
]


@pytest.mark.parametrize(("body", "codes"), WITHOUT_A_TYPE)
def test_a_transaction_of_an_object_without_a_type(tmp_path: Path, body: str, codes: list[str]) -> None:
    """No function is looked for by its name: only ``commit()`` and ``rollback()`` are reported, in the next run too."""
    source = f"from vendor import made\nfrom app.unit import Base\nasync def h(x, base: Base):\n    {body}\n"
    files = {"src/app/m.py": source, "src/app/unit.py": UNIT}
    first = convert_files(tmp_path / "first", files)
    assert [(entry.code, entry.path.name) for entry in first.entries] == [(code, "m.py") for code in codes]
    assert convert_files(tmp_path / "again", files | first.files).codes == codes


KEEPER = (
    "class {}:\n    def __init__(self, s: AsyncSession):\n        self.s = s\n    async def go(self, other):\n"
    "        {}\n"
)
HELD = "self.tx = self.s.begin()"
ENTERS = "async with self.tx:\n            pass"
ENTERS_ONE = KEEPER.format("A", f"{HELD}\n        {ENTERS}")
SIBLINGS = (
    KEEPER.format("Base", "pass") + "class A(Base):\n    def begin(self):\n        self.tx = self.s.begin()\n"
    "class B(Base):\n    async def end(self):\n        await self.tx\n"
)
ATTRIBUTES = [
    # in the class, in a class it derives from and in one that derives from it
    (ENTERS_ONE, 0),
    (KEEPER.format("A", HELD) + "class B(A):\n    async def end(self):\n        await self.tx\n", 0),
    (f"class B:\n    async def end(self):\n        {ENTERS}\n" + KEEPER.format("A(B)", HELD), 0),
    (KEEPER.format("A", HELD) + "async def end(a: A):\n    await a.tx\n", 0),
    (KEEPER.format("A", HELD) + "async def end(a):\n    await a.tx\nasync def run():\n    await end(A(1))\n", 0),
    (KEEPER.format("A", "self.all['x'] = self.s.begin()\n        await self.all['x']"), 0),
    (KEEPER.format("A", "A.tx = self.s.begin()\n        await self.tx"), 0),
    # another class, also one with the same base, or another variable
    (ENTERS_ONE + KEEPER.format("B", f"{HELD}\n        with self.tx:\n            pass"), 1),
    (KEEPER.format("A", HELD) + "class B:\n    async def end(self):\n        await self.tx\n", 1),
    (SIBLINGS, 1),
    (KEEPER.format("A", "other.tx = self.s.begin()\n        await self.tx"), 1),
    (KEEPER.format("A", "other['t'] = self.s.begin()") + "async def end(other):\n    await other['t']\n", 1),
    (KEEPER.format("A", "other['t'] = self.s.begin()") + "async def end(other):\n    await other\n", 1),
    (KEEPER.format("A", "ALL['t'] = self.s.begin()") + "async def end():\n    await ALL['t']\n", 0),
]


@pytest.mark.parametrize(("source", "count"), ATTRIBUTES)
def test_transactions_in_attributes_and_items(tmp_path: Path, source: str, count: int) -> None:
    """An attribute is one of its class, of the bases of that and of its subclasses; an item, one of its variable."""
    source = f"from sqlalchemy.ext.asyncio import AsyncSession\nALL = {{}}\n{source}"
    assert convert_files(tmp_path, {"src/app/m.py": source}).codes == ["CV032"] * count


COROUTINE = [
    # what ``await`` gives here is the transaction: the function begins it when its callers use it as begun
    ("s.flush()\n    return s.begin()", "with begun(session):\n        pass", 1),
    ("s.flush()\n    return s.begin()", "t = begun(session)\n    t.rollback()", 0),
    ("s.flush()\n    return s.begin()", "async with begun(session):\n        pass", 0),
    ("s.flush()\n    return s.begin()", "t = await begun(session)\n    await t.commit()", 0),
    ("await s.flush()\n    return s.begin()", "with await begun(session):\n        pass", 1),
    ("await s.flush()\n    return s.begin()", "async with begun(session):\n        pass", 1),
    ("await s.flush()\n    return s.begin()", "t = await begun(session)\n    await t.commit()", 0),
    ("await s.flush()\n    return s.begin()", "async with await begun(session):\n        pass", 0),
    ("await s.flush()\n    return s.begin()", "t = await begun(session)\n    await t", 0),
    ("s.flush()\n    return s.begin()", "t = begun(session)\n    async with t:\n        pass", 0),
    # a plain function gives it, and ``await`` starts it
    ("return s.begin()", "t = await begun(session)\n    await t.commit()", 0),
]


@pytest.mark.parametrize(("gives", "body", "count"), COROUTINE)
def test_a_transaction_that_a_coroutine_gives(tmp_path: Path, gives: str, body: str, count: int) -> None:
    """``await`` before a call starts what a plain function returns, and not what a coroutine function does."""
    is_async = "async " if "await" in gives else ""
    source = f"{MODULE}{is_async}def begun(s: Session):\n    {gives}\n{AFTER}{body}\n"
    assert convert_files(tmp_path, {"src/app/m.py": source}).codes == ["CV032"] * count


def test_a_project_is_followed_once(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    """The modules of a conversion share what is known of its values: to find it reads the whole project."""
    made = Mock(wraps=Flow)
    monkeypatch.setattr(analysis, "Flow", made)
    held = f"{MODULE}{AFTER}ctx.tx = session.begin()\n"
    project = convert_files(tmp_path, {f"src/app/{name}.py": held for name in ("m", "n", "o")})
    assert [code for code in project.codes if code == "CV032"] == ["CV032"] * 3
    runs = 2  # ``convert_files`` converts twice
    assert made.call_count == runs


def test_where_a_sync_session_blocks(tmp_path: Path) -> None:
    """A function that async code calls has the entry; one that runs in a thread stays as it is, and has that said."""
    others = {
        "helpers": (
            "from sqlalchemy import create_engine\nfrom sqlalchemy.orm import Session\nold = create_engine('x')\n"
            "def direct():\n    with Session(old) as s:\n        return s.scalar(1)\n"
            "def threaded():\n    with Session(old) as t:\n        return t.scalar(1)\n"
        ),
        "routes": (
            "from fastapi import APIRouter\nfrom app.helpers import threaded\nrouter = APIRouter()\n"
            "@router.get('/')\ndef route():\n    return threaded()\n"
        ),
    }
    body = "from anyio import to_thread\n    from app.helpers import direct, threaded\n    direct()"
    result, entries = converted(tmp_path, f"{body}\n    await to_thread.run_sync(threaded)", **others)
    assert result == f"{body}\n    await to_thread.run_sync(threaded)"
    assert entries == [("CV024", "with Session(old) as s:"), ("CV021", "def threaded():")]
    test = f"{MODULE}def test_it(session):\n    session.flush()\n    with Session(old) as s:\n        s.scalar(1)\n"
    assert convert_files(tmp_path / "tested", {"tests/test_it.py": test}).entries == []
    # On an async engine, a test has the entry whose advice has a sync engine too: a test may block.
    test = "from sqlalchemy.orm import Session\nfrom app.m import engine\n"
    test += "async def test_it():\n    with Session(engine) as s:\n        s.scalar(1)\n"
    [entry] = convert_files(tmp_path / "engine", {"src/app/m.py": MODULE, "tests/test_it.py": test}).entries
    assert (entry.code, entry.fix) == ("CV030", findings.MAKE_ASYNC)


ON_ASYNC_ENGINE = [
    ("with Session(engine) as s:", "Session(engine)", "app.m.h"),
    ("s = Session(engine)\n    with s:", "Session(engine)", "app.m.h"),
    ("with sessionmaker(engine)() as s:", "sessionmaker(engine)", "app.m.h"),
    ("with sessionmaker(bind=engine).begin() as s:", "sessionmaker(bind=engine)", "app.m.h"),
    # a factory is what has to be changed, wherever it is and however many get a session of it
    (
        "own = sessionmaker(engine)\n    with own() as t:\n        t.commit()\n    with own() as s:",
        *("sessionmaker(engine)", "app.m.h"),
    ),
    ("with shared() as s:", "sessionmaker(engine)", "app.helpers"),
    ("with Keeper().mk() as s:", "sessionmaker(engine)", "app.helpers.Keeper.__init__"),
]


@pytest.mark.parametrize(("body", "maker", "holder"), ON_ASYNC_ENGINE)
def test_a_sync_session_on_an_async_engine(tmp_path: Path, body: str, maker: str, holder: str) -> None:
    """It has one entry, the same in the next run, and the advice ends in a project that has none."""
    source = f"{MODULE}from kwik.database import create_async_session, create_async_session_factory\n"
    source += f"from app.helpers import Keeper, shared\n{BEFORE}{body}\n        s.scalar(1)\n"
    helpers = (
        "from kwik.database import create_async_session_factory\nfrom sqlalchemy.orm import sessionmaker\n"
        "from app.m import engine\n{}\nclass Keeper:\n    def __init__(self):\n        {}\n"
    )
    own = [f"{name} = sessionmaker(engine)" if name in body else "pass" for name in ("shared", "self.mk")]
    own[1] = "self.mk = sessionmaker(engine)" if "mk" in body else "pass"
    files = {"src/app/m.py": source, "src/app/helpers.py": helpers.format(*own)}
    first = convert_files(tmp_path / "first", files)
    message = f"`{holder}` makes a sync session with `{maker}` on an async engine, and raises when it uses it"
    made = "create_async_session"
    if maker != "Session(engine)":
        message = f"`{holder}` makes a factory of sync sessions with `{maker}` on an async engine, and what it gives "
        message, made = f"{message}`app.m.h` raises when it is used", "create_async_session_factory"
    assert [(entry.code, entry.message) for entry in first.entries] == [("CV024", message)]
    assert f"`kwik.database.{made}`" in (first.entries[0].fix or "")
    again = convert_files(tmp_path / "again", files | first.files)
    assert [(entry.code, entry.message) for entry in again.entries] == [("CV024", message)]
    corrected = {name: text.replace(maker, f"{made}(engine)") for name, text in first.files.items()}
    last = convert_files(tmp_path / "corrected", files | corrected)
    assert last.entries == []
    assert last.files["src/app/m.py"].endswith("        await s.scalar(1)\n")


@pytest.mark.parametrize("annotation", ["", ": Engine"])
@pytest.mark.parametrize(
    ("helper", "body", "made"),
    [
        ("def go(e{}):\n    with Session(e) as s:\n        s.scalar(1)\n", "go(engine)", "makes a sync session"),
        (
            "def go(e{}):\n    return sessionmaker(e)\n",
            "with go(engine)() as one:\n        one.scalar(1)",
            "makes a factory of sync sessions",
        ),
        (
            "class go:\n    def __init__(self, e{}):\n        self.new = sessionmaker(e)\n",
            "with go(engine).new() as one:\n        one.scalar(1)",
            "makes a factory of sync sessions",
        ),
    ],
)
def test_a_sync_session_on_an_engine_that_a_helper_gets(
    tmp_path: Path, helper: str, body: str, made: str, annotation: str
) -> None:
    """It raises there too, so it has the one entry of the others, and no advice that keeps it on that engine."""
    result, entries = with_helper(tmp_path, helper.format(annotation), body)
    maker = "sessionmaker(e)" if "sessionmaker" in helper else "Session(e)"
    assert entries == [("CV024", next(line.strip() for line in helper.splitlines() if maker in line))]
    assert result.count(maker) == 1
    [entry] = convert_files(tmp_path, {}).entries
    assert f"{made} with `{maker}` on an async engine" in entry.message
    assert "run_blocking" not in (entry.fix or "")


GIVEN_ENGINE = [
    (
        "class Store:\n    def __init__(self, e: Engine):\n        self.e = e\n",
        "Session(self.e)",
        "Store(engine).load()",
    ),
    ("class Store:\n    def __init__(self, e):\n        self.e = e\n", "Session(bind=self.e)", "Store(engine).load()"),
    ("STORE", "Session(self.e)", "store.load()"),
    ("def load(e: Engine):\n", "Session(e)", "load(engine)"),
    ("def load(e):\n", "Session(e)", "load(e=engine)"),
    ("def load(e=engine):\n", "Session(e)", "load()"),
    ("def load(app):\n", "Session(app.engine)", "load(Holder(engine))"),
]
"""How a function gets an engine, how it makes its session, and how async code calls it."""


@pytest.mark.parametrize(("start", "maker", "call"), GIVEN_ENGINE)
def test_a_sync_session_on_an_engine_that_is_given(tmp_path: Path, start: str, maker: str, call: str) -> None:
    """The engine is an async one wherever it comes from, so a thread is no help, and the advice ends in no entry."""
    [store, *_] = GIVEN_ENGINE
    start, end = (store[0], "store = Store(engine)\n") if start == "STORE" else (start, "")
    indent = "        " if start.startswith("class") else "    "
    start += "    def load(self):\n" if start.startswith("class") else ""
    helpers = (
        "from kwik.database import create_async_session\nfrom sqlalchemy import Engine\n"
        f"from sqlalchemy.orm import Session\nfrom app.m import engine\n{start}{indent}with {maker} as s:\n"
        f"{indent}    return s.scalar(1)\n{end}"
    )
    names_ = "Store, store" if end else "Store" if "Store" in call else "load"
    holder = "class Holder:\n    def __init__(self, engine):\n        self.engine = engine\n"
    source = f"{MODULE}from app.helpers import {names_}\n{holder}{BEFORE}{call}\n"
    files = {"src/app/m.py": source, "src/app/helpers.py": helpers}
    first = convert_files(tmp_path / "first", files)
    again = convert_files(tmp_path / "again", files | first.files)
    for entries in (first.entries, again.entries):
        [entry] = [one for one in entries if one.code != "CV021"]
        assert (entry.code, "on an async engine, and raises when it uses it" in entry.message) == ("CV024", True)
        assert "`kwik.database.create_async_session`" in (entry.fix or "")
    corrected = maker.replace("Session(bind=", "Session(").replace("Session(", "create_async_session(")
    last = {name: text.replace(maker, corrected) for name, text in first.files.items()}
    result = convert_files(tmp_path / "corrected", files | last)
    assert result.entries == []
    assert result.files["src/app/m.py"].endswith(f"await {call}\n")
    assert f"async with {corrected} as s:" in result.files["src/app/helpers.py"]


def test_a_sync_session_on_an_async_engine_in_a_route_that_awaits_nothing(tmp_path: Path) -> None:
    """The route stays in its thread, and the session raises there: it is not right as it is, in either run."""
    store = "class Store:\n    def __init__(self, engine):\n        self.engine = engine\n"
    store += "    def load(self):\n        with {}(self.engine) as s:\n            return s.scalar(1)\n"
    route = f"{MODULE}from kwik.database import create_async_session\n{store}"
    route += "def route():\n    return Store(engine).load()\n"
    first = convert_files(tmp_path / "first", {"src/app/m.py": route.format("Session")})
    again = convert_files(tmp_path / "again", first.files)
    for entries in (first.entries, again.entries):
        assert [(entry.code, "on an async engine" in entry.message) for entry in entries] == [("CV024", True)]
    last = first.files["src/app/m.py"].replace("with Session(self", "with create_async_session(self")
    result = convert_files(tmp_path / "last", {"src/app/m.py": last})
    assert result.entries == []
    assert "async def route():\n    return await Store(engine).load()\n" in result.files["src/app/m.py"]


def test_a_store_with_a_session_factory_of_the_engine_that_it_is_given(tmp_path: Path) -> None:
    """All that it makes has the same thing to do, and nothing of it is on a side that stays sync."""
    source = (
        f"{MODULE}class Store:\n    def __init__(self, engine):\n        self.engine = engine\n"
        "        self.make = sessionmaker(engine)\n    def one(self):\n        with Session(self.engine) as s:\n"
        "            return s.scalar(1)\n    def two(self):\n        with self.make() as s:\n"
        "            return s.scalar(1)\n"
        "store = Store(engine)\ndef route():\n    return store.one(), store.two()\n"
    )
    entries = convert_files(tmp_path, {"src/app/m.py": source}).entries
    lines = [source.splitlines()[entry.line - 1].strip() for entry in entries]
    assert [(entry.code, line) for entry, line in zip(entries, lines, strict=True)] == [
        ("CV024", "self.make = sessionmaker(engine)"),
        ("CV024", "with Session(self.engine) as s:"),
    ]


def test_a_sync_session_on_an_async_engine_in_a_thread(tmp_path: Path) -> None:
    """It works in no thread either, also when nothing says what runs the code."""
    for number, call in enumerate(("await run_blocking(lambda: {})", "made(lambda: {})")):
        for engine, codes in (("engine", ["CV024"]), ("old", [])):
            body = call.format(f"Session({engine}).scalar(1)")
            source = f"{MODULE}from kwik.concurrency import run_blocking\n{AFTER}{body}\n"
            assert convert_files(tmp_path / f"{number}{engine}", {"src/app/m.py": source}).codes == codes


def test_a_sync_factory_with_another_engine(tmp_path: Path) -> None:
    """A sync factory that is given the engine later has nothing else, and one of a script is for its engine."""
    _, entries = converted(tmp_path / "two", "with maker(bind=engine) as s:\n        s.scalar(1)")
    assert entries == [("CV024", "with maker(bind=engine) as s:")]
    # a script and a route: the one entry is for the engine that they share, also when it is an async one already
    script = "from app.m import both\ndef main():\n    both()\n"
    both = "def both():\n    with Session(engine) as s:\n        s.scalar(1)\n"
    source = f"{MODULE}{both}async def route():\n    used()\n    both()\n"
    settings = '[tool.kwik-migrate]\nasync_roots = ["app.m.route"]\nkeep_sync = ["app.script"]\n'
    files = {"pyproject.toml": settings, "src/app/m.py": source, "src/app/script.py": script}
    first = convert_files(tmp_path / "three", files)
    assert first.codes == ["CV020"]
    [entry] = convert_files(tmp_path / "again", files | first.files).entries
    assert (entry.code, entry.line, entry.fix) == ("CV020", first.entries[0].line, first.entries[0].fix)


def test_a_sync_session_in_the_place_of_an_async_one(tmp_path: Path) -> None:
    """The analysis says that a call may get either, which is the one entry; the same session elsewhere has its own."""
    load = "def load(s: Session):\n    s.flush()\n"
    source = f"{MODULE}{load}{BEFORE}load(session if name else Session(old))\n    s = Session(old)\n"
    project = convert_files(tmp_path, {"src/app/m.py": source})
    assert found(project, source, {}) == [
        ("CV022", "load(session if name else Session(old))"),
        ("CV024", "s = Session(old)"),
    ]


IN_THREAD = (
    "import asyncio\ndef on(f):\n    async def go():\n        return await asyncio.to_thread(f)\n    return go\n"
)
IN_THREADS = [
    ("await to_thread.run_sync(lambda: read(1))", False),
    ("made.submit(lambda: read(1))", False),
    ("await made.run_in_executor(None, lambda: read(1))", False),
    ("await run_blocking(lambda: read(1))", False),
    ("job = lambda: read(1)\n    await run_blocking(job)", False),
    ("await run_blocking(lambda: Session(old).scalar(1))", False),
    ("await run_blocking(read, 1)", False),
    ("after_commit(session, lambda: read(1))", False),
    ("await run_blocking(partial(lambda n: read(n), 1))", False),
    ("job = partial(lambda n: read(n), 1)\n    made.submit(job)", False),
    ("sorted(name, key=partial(lambda n, m: read(n), 1))", True),
    ("await run_blocking(lambda: read(1))\n    await to_thread.run_sync(read, 2)", False),
    ("await run_blocking(lambda: read(1))\n    read(2)", True),
    ("sorted(name, key=lambda n: read(n))", True),
    # it is not known what runs this one, nor where
    ("made(lambda: read(1))", False),
]


@pytest.mark.parametrize("before", [BEFORE, AFTER])
@pytest.mark.parametrize(("body", "blocks"), IN_THREADS)
def test_sync_sessions_in_threads(tmp_path: Path, before: str, body: str, *, blocks: bool) -> None:
    """What a lambda that is given to a thread calls does not block the event loop, unless other code calls it too."""
    read = "def read(n):\n    return inner(n)\ndef inner(n):\n    with Session(old) as s:\n        return s.scalar(n)\n"
    imports = "from functools import partial\nfrom anyio import to_thread\nfrom kwik.concurrency import run_blocking\n"
    source = f"{MODULE}{imports}{read}{before}{body}\n"
    project = convert_files(tmp_path, {"src/app/m.py": source})
    entry = ("CV024", "with Session(old) as s:") if blocks else ("CV021", "def inner(n):")
    assert found(project, source, {}) == [entry]


PLACES = [
    ("async def h():\n    {}\n", True),
    ("def read():\n    {}\nasync def h():\n    read()\n", True),
    ("async def h():\n    def read():\n        {}\n    read()\n", True),
    ("async def h(xs):\n    sorted(xs, key=lambda x: {})\n", True),
    ("async def h(xs):\n    go = lambda: {}\n    go()\n", True),
    ("async def h(xs):\n    any({} for x in xs)\n", True),
    ("class C:\n    @property\n    def p(self):\n        return {}\nasync def h(c: C):\n    c.p\n", True),
    (
        (
            "def on(f):\n    def go():\n        return f()\n    return go\n"
            "@on\ndef read():\n    {}\nasync def h():\n    read()\n"
        ),
        True,
    ),
    # an object without a type, by where it is made
    ("class C:\n    def read(self):\n        {}\nasync def h(x):\n    c = C() if x else None\n    c.read()\n", True),
    # in a thread, and where it is not known what runs it, or whether it does
    ("def read():\n    {}\nasync def h():\n    await run_blocking(read)\n", False),
    ("async def h():\n    await run_blocking(lambda: {})\n", False),
    ("def read():\n    yield {}\nasync def h():\n    await run_blocking(list, read())\n", False),
    (f"{IN_THREAD}@on\ndef read():\n    {{}}\nasync def h():\n    await read()\n", False),
    ("async def h():\n    made(lambda: {})\n", False),
    (
        (
            "if made:\n    async def read():\n        pass\nelse:\n    def read():\n        {}\n"
            "async def h():\n    await read()\n"
        ),
        False,
    ),
    ("def read():\n    {}\nasync def h():\n    atexit.register(read)\n", False),
    ("@router.get('/')\ndef h():\n    {}\n", False),
]


@pytest.mark.parametrize(("source", "blocks"), PLACES)
def test_a_sync_session_blocks_where_other_calls_do(tmp_path: Path, source: str, *, blocks: bool) -> None:
    """Both reports have one answer to what the event loop runs."""
    header = (
        "import atexit\nimport requests\nfrom fastapi import APIRouter\nfrom kwik.concurrency import run_blocking\n"
        "from sqlalchemy import create_engine\nfrom sqlalchemy.orm import Session\nfrom vendor import made\n"
        "old = create_engine('x')\nrouter = APIRouter()\n"
    )
    settings = '[tool.kwik-migrate]\nasync_roots = ["app.m.h"]\n'
    found = {}
    for code, call in (("CV070", "requests.get(1)"), ("CV024", "Session(old).get(1, 1)")):
        files = {"pyproject.toml": settings, "src/app/m.py": f"{header}{source.format(call)}"}
        entries = convert_files(tmp_path / code, files).entries
        found[code] = [entry.line for entry in entries if entry.code == code]
    assert found["CV024"] == found["CV070"]
    assert len(found["CV070"]) == blocks


ASKS = "async def h(ctx{}):\n    if inspect.iscoroutinefunction({}):\n        await made(ctx)\n"
CALL = "def call({}):\n    return 1 if inspect.iscoroutinefunction(fn) else 2\n"
SPEC = "class Spec:\n    def __init__(self, fn):\n        self.fn = fn\n    def asks(self, name):\n        return {}\n"
GET = "kwik.crud.autocrud.AutoCRUD.get"
QUESTIONS = [
    # a function that is converted, by its name or by what the callers in sight pass
    ("", ASKS.format("", "g"), ["app.m.g"]),
    ("", ASKS.format("", "g") + "    assert inspect.iscoroutinefunction(k)\n", ["app.m.g"]),
    (
        "",
        "async def h(ctx):\n    assert inspect.iscoroutinefunction(k) or inspect.iscoroutinefunction(g)\n",
        ["app.m.g"],
    ),
    (CALL.format("fn"), "X = call(g), call(k), call(made())\n", ["app.m.g"]),
    (CALL.format("fn=g"), "X = call()\n", ["app.m.g"]),
    (SPEC.format("inspect.iscoroutinefunction(self.fn)"), "X = Spec(g)\n", ["app.m.g"]),
    # a coroutine of kwik or of a session
    ("", ASKS.format("", "crud_users.get"), [GET]),
    (CALL.format("fn"), "X = call(crud_users.get), call(g)\n", ["app.m.g", GET]),
    ("", ASKS.format(", s: Session", "s.scalar"), ["sqlalchemy.orm.Session.scalar"]),
    ("", ASKS.format(", c: Context", "c.session.commit"), ["sqlalchemy.ext.asyncio.AsyncSession.commit"]),
    # what cannot be followed
    (CALL.format("fn"), "", []),
    (
        CALL.format("fn, f").replace("(fn)", "(fn) or inspect.iscoroutinefunction(f)"),
        "X = call(made(), g)\n",
        ["app.m.g"],
    ),
    (CALL.format("fn=g"), "", []),
    (CALL.format("*fns, fn"), "X = call(1, **made)\n", []),
    ("def call(*fns):\n    return [inspect.iscoroutinefunction(fn) for fn in fns]\n", "X = call(g)\n", []),
    (
        "HOOKS = [g, k]\n",
        "async def h(ctx):\n    for fn in HOOKS:\n        assert inspect.iscoroutinefunction(fn)\n",
        [],
    ),
    ("HOOKS = {'g': g}\n", ASKS.format(", name", "HOOKS.get(name)"), []),
    ("HOOKS = {'g': g}\n", ASKS.format(", name", "{**HOOKS}[name]"), []),
    (SPEC.format("inspect.iscoroutinefunction(getattr(self, name))"), "", []),
    ("class Hook(Protocol):\n    def __call__(self): ...\n", ASKS.format(", hook: Hook", "hook"), []),
    # nothing that becomes a coroutine function
    ("", ASKS.format("", "k"), None),
    ("", ASKS.format("", "made"), None),
    ("", ASKS.format("", "lambda: 1"), None),
    ("", ASKS.format(", s: Session", "s.add"), None),
    ("", ASKS.format(", s: Session", "s.begin"), None),
    (CALL.format("fn"), "X = call(k), call(None), call(str)\n", None),
    (SPEC.format("inspect.iscoroutinefunction(self)"), "", None),
    ("", "async def h(ctx):\n    return inspect.iscoroutinefunction()\n", None),
]


@pytest.mark.parametrize(("before", "asks", "functions"), QUESTIONS)
def test_questions_for_coroutine_functions(tmp_path: Path, before: str, asks: str, functions: list[str] | None) -> None:
    """A branch has one entry: with the functions that become coroutines, or as one that nothing can be told of."""
    header = (
        "import inspect\nfrom typing import Protocol\nfrom kwik.crud import Context, crud_users\n"
        "from sqlalchemy.orm import Session\nfrom vendor import made\n"
    )
    both = "def g(ctx):\n    return crud_users.get(entity_id=1, context=ctx)\ndef k(ctx):\n    return ctx\n"
    project = convert_files(tmp_path, {"src/app/m.py": f"{header}{both}{before}{asks}"})
    entries = [entry for entry in project.entries if entry.code == "CV033"]
    if functions is None:
        assert entries == []
        return
    [entry] = entries
    verb = "become coroutine functions" if len(functions) > 1 else "becomes a coroutine function"
    named = f"and {', '.join(f'`{name}`' for name in functions)} {verb}: other code runs than before"
    unknown = "and nothing tells which functions arrive there: for one that becomes a coroutine function, other code"
    assert (named if functions else unknown) in entry.message
    assert (entry.fix or "").startswith("check that" if functions else "look at what is given there")


@pytest.mark.parametrize("before", ["", "def g(ctx):\n    return crud_users.get(entity_id=1, context=ctx)\n"])
def test_questions_in_code_of_kwik_2(tmp_path: Path, before: str) -> None:
    """Without a function that is converted, none becomes a coroutine one, so nothing has to be looked at."""
    source = (
        "import inspect\nfrom kwik.crud import crud_users\nfrom vendor import made\n"
        f"def call(fn):\n    return inspect.iscoroutinefunction(fn)\n{before}"
        "async def h(ctx, name, s):\n    call(made())\n    assert inspect.iscoroutinefunction(name)\n"
        "    assert inspect.iscoroutinefunction(crud_users.get)\n    await crud_users.get(entity_id=1, context=ctx)\n"
    )
    count = 3 if before else 0
    assert convert_files(tmp_path, {"src/app/m.py": source}).codes.count("CV033") == count


def test_a_question_next_to_one_of_unknown_functions(tmp_path: Path) -> None:
    """The entry shows the question whose function is known; code that stays sync has the sync session."""
    source = (
        "import inspect\nfrom app.n import g\nfrom sqlalchemy.orm import Session\n"
        "def h(name, s: Session):\n    assert inspect.iscoroutinefunction(name) or inspect.iscoroutinefunction(g)\n"
        "    return inspect.iscoroutinefunction(s.scalar)\n"
    )
    known = "from kwik.crud import crud_users\ndef g(ctx):\n    return crud_users.get(entity_id=1, context=ctx)\n"
    settings = '[tool.kwik-migrate]\nasync_roots = ["app.n"]\nkeep_sync = ["app.m"]\n'
    files = {"pyproject.toml": settings, "src/app/m.py": source, "src/app/n.py": known}
    asked = [entry.message for entry in convert_files(tmp_path, files).entries if entry.code == "CV033"]
    becomes = "`app.n.g` becomes a coroutine function: other code runs than before"
    assert asked == [f"`app.m.h` asks `inspect.iscoroutinefunction(g)`, and {becomes}"]


def test_questions_of_tests(tmp_path: Path) -> None:
    """Each conditional expression is a branch of its own; a test has an entry only for what is certain."""
    source = "from kwik.crud import crud_users\ndef g(ctx):\n    return crud_users.get(entity_id=1, context=ctx)\n"
    test = (
        "import inspect\nfrom app.m import g\ndef test_it(name):\n    print(1 if inspect.iscoroutinefunction(g) else 2,"
        " 1 if inspect.iscoroutinefunction(name) else 2, 1 if inspect.iscoroutinefunction(g) else 2)\n"
    )
    project = convert_files(tmp_path, {"src/app/m.py": source, "tests/test_it.py": test})
    asked = [entry.message for entry in project.entries if entry.code == "CV033"]
    assert ["`app.m.g` becomes" in message for message in asked] == [True, True]


ASKS = "`{}` asks for the class `{}` of an object that may be an `{}`: other code runs then"
AS_WELL = "ask for `{0}` as well, or for it alone when the object is always async"

ALIAS = (
    "from typing import Annotated\nfrom fastapi import APIRouter, Depends, Request\n"
    "from sqlalchemy.orm import Session\nrouter = APIRouter()\ndef get_db(request: Request):\n"
    "    with request.app.state.SessionLocal() as session:\n        yield session\n"
    "Db = Annotated[Session, Depends(get_db)]\n"
    "def kind(session: Db):\n    return isinstance(session, Session)\n"
    "def through(session: Db):\n    return kind(session)\ndef untyped(session):\n    return kind(session)\n"
    "class Holder:\n    def __init__(self, session: Db):\n        self.session = session\n"
    "    def kind(self):\n        return isinstance(self.session, Session)\nclass Own(Holder): ...\n"
    "@router.get('/')\ndef route(session: Db):\n    session.flush()\n    return through(session), Own(session).kind()\n"
)
"""Functions and a class whose session has the type of a dependency, and which nothing makes coroutines."""
MAKES = (
    "from kwik.database import create_engine, create_session\nfrom app.m import Holder, Own, kind, through, untyped\n"
)


@pytest.mark.parametrize(
    ("call", "asked"),
    [
        ("kind(session)", ["app.m.kind"]),
        ("through(session)", ["app.m.kind"]),
        ("untyped(session)", ["app.m.kind"]),
        ("Holder(session).kind()", ["app.m.Holder.kind"]),
        ("Own(session)", ["app.m.Holder.kind"]),
        ("kind(session), Holder(session)", ["app.m.kind", "app.m.Holder.kind"]),
        ("print(session)", []),
    ],
)
@pytest.mark.parametrize("place", ["script", "main", "test"])
def test_the_class_of_an_object_that_a_dependency_gives_and_sync_code_too(
    tmp_path: Path, place: str, call: str, asked: list[str]
) -> None:
    """The type of the parameter says that it is async, and code that gives it a sync one says otherwise."""
    script = f"{MAKES}def main():\n    session = create_session(create_engine('x'))\n    {call}\n"
    test = f"{MAKES}def test_a(sync_session):\n    session = sync_session\n    {call}\n"
    files = {"src/app/m.py": ALIAS, "pyproject.toml": '[tool.kwik-migrate]\nkeep_sync = ["app.kept"]\n'}
    main = f'{script}if __name__ == "__main__":\n    main()\n'  # no setting has it, and it stays sync as well
    files |= {
        "script": {"src/app/kept.py": script},
        "main": {"src/app/other.py": main},
        "test": {"tests/test_m.py": test},
    }[place]
    found = convert_files(tmp_path, files)
    entries = [entry.message for entry in found.entries if entry.code == "CV033"]
    assert entries == [ASKS.format(name, "Session", "AsyncSession") for name in asked]
    left = found.files["src/app/m.py"].count(", Session)")
    assert left == len(asked)


@pytest.mark.parametrize(
    ("body", "asked"),
    [
        ("return isinstance(o, Session)", [("Session", "AsyncSession")]),
        ("return isinstance(o, (int, orm.Session))", [("Session", "AsyncSession")]),
        ("return type(o) is Engine", [("Engine", "AsyncEngine")]),
        (
            "match o:\n        case Session():\n            x()\n        case orm.sessionmaker():\n            x()",
            [("Session", "AsyncSession"), ("sessionmaker", "async_sessionmaker")],
        ),
        ("return isinstance(o, KINDS)", [("Session", "AsyncSession")]),
        ("return isinstance(o, (Session, AsyncSession))", []),
        ("return isinstance(o, int)", []),
    ],
)
def test_questions_for_a_class(tmp_path: Path, body: str, asked: list[tuple[str, str]]) -> None:
    """Of an object that may be an async one, the code asks for the sync class: one entry for each class."""
    source = (
        f"{MODULE}from sqlalchemy import orm\nKINDS = (Session, int)\ndef go(o):\n    {body}\n{BEFORE}go(session)\n"
    )
    project = convert_files(tmp_path, {"src/app/m.py": source})
    entries = [(entry.code, entry.message, entry.fix) for entry in project.entries]
    assert entries == [
        ("CV033", ASKS.format("app.m.go", sync, async_), AS_WELL.format(async_)) for sync, async_ in asked
    ]
    assert body in project.files["src/app/m.py"]
    again = convert_files(tmp_path, {}).entries
    assert [(entry.code, entry.message, entry.fix) for entry in again] == entries


@pytest.mark.parametrize(
    ("route", "count"),
    [
        ("def h(session: Session):\n    go(session)\n", 1),
        ("def h(session: Db):\n    go(session)\n", 1),
        ("def h():\n    with factory() as s:\n        go(s)\n", 1),
        ("def h():\n    factory().scalar(1)\n", 0),
        ("def h():\n    go(old)\n", 0),
        # code that nothing in sight runs has the engine of its module, and any session that it is given
        ("def h():\n    factory().scalar(1)\nclass Job:\n    def run(self):\n        go(engine)\n", 1),
        ("def h():\n    factory().scalar(1)\nclass Job:\n    def run(self, s: Session):\n        go(s)\n", 0),
    ],
)
def test_a_question_in_the_next_run(tmp_path: Path, route: str, count: int) -> None:
    """What the first run made async is still given to the code that asks, also when no session awaits anything."""
    imports = MODULE.partition("def used()")[0]
    source = f"{imports}def go(o):\n    return isinstance(o, Session)\n{route}"
    settings = {"pyproject.toml": '[tool.kwik-migrate]\nasync_roots = ["app.m.h"]\n'}
    first = convert_files(tmp_path, settings | {"src/app/m.py": source})
    assert first.codes == convert_files(tmp_path, settings).codes == ["CV033"] * count


KEEPS = (
    "to keep it, use {} as the target: it works there as before, at the end of each transaction and savepoint. "
    "`kwik.database.after_commit` is only for work that follows a commit: it runs nothing after a rollback or a "
    "savepoint"
)
CALLS = (
    "call `kwik.database.after_commit(session, function, ...)`, without `await`, in the async code that changes the "
    "data, before it commits and not from inside the listener that it replaces; it runs a coroutine function in the "
    "event loop and any other in a thread, so pass plain data and no objects of the session. It takes only a session "
    "that kwik made, as `kwik.database.create_async_session` does: for another one, listen on `{}`"
)
DROPS = (
    "drop it with the listener that `kwik.database.after_commit` takes the place of; for a listener that stays, use "
    "`{}` as the target"
)
OPENS = (
    "write `async with engine.connect() as connection` in the place where it is made, which closes it: one that is "
    "open already cannot be entered. What `await` opened is closed by hand, with `await connection.close()`"
)
BEGINS = (
    "start it with `await`, as in `transaction = await {}`, and await its `commit()` and `rollback()`; or enter the "
    "call itself with `async with`, but not both"
)
SYNC = "call it on the sync one: `await {}.run_sync(lambda sync: sync.{}(...))`"
ROWS = "; to change many rows, `execute` takes a statement with a list of values"
RESULT = (
    "enter the result with `async with` where `begun` is used, and leave `begun` as it is: nothing is begun before that"
)
START_RESULT = (
    "start the result of `begun` with `await` where code gets it, before it uses the session, and await its `{}()`; or "
    "enter it with `async with`, which commits it. Leave `begun` as it is"
)
AWAITS = (
    "write `await {}`: without it, the call does nothing. The transaction has to be started before that, and before "
    "the session is used"
)
ENDS = "end it with `await {0}.commit()` or `await {0}.rollback()`"
STARTS = (
    "`await` has begun it by then: leave the `with` out, and await its `commit()` or `rollback()`; or take the `await` "
    "from `{}`, and enter the transaction with `async with`"
)
BEGUN = "def begun(s: AsyncSession):\n    {}\n"
CALLED = "with begun(session):\n        print()"
ADVICE = [
    ("", "event.listen(session, 'after_transaction_end', x)", KEEPS.format("`session.sync_session`")),
    ("", "event.remove(session or db, 'after_transaction_end', x)", KEEPS.format("`(session or db).sync_session`")),
    (
        "",
        "event.listen(factory, 'after_transaction_end', x)",
        KEEPS.format("the class `sqlalchemy.orm.Session`, which hears every session, or the `sync_session` of each"),
    ),
    ("", "event.listen(db, 'after_commit', x)", CALLS.format("db.sync_session")),
    ("", "event.remove(db, 'after_commit', x)", DROPS.format("db.sync_session")),
    ("", "with closing(engine.connect()) as c:\n        print(c)", OPENS),
    ("", "with ExitStack() as stack:\n        stack.enter_context(engine.connect())", OPENS),
    ("", "with closing(session) as s:\n        print(s)", "enter `session` itself with `async with`, which closes it"),
    ("", "ctx.tx = session.connection().begin()", BEGINS.format("(await session.connection()).begin()")),
    ("", "session.connection().detach()", SYNC.format("(await session.connection())", "detach")),
    ("", "session.prepare()", SYNC.format("session", "prepare")),
    ("", "session.bulk_insert_mappings(x, [])", SYNC.format("session", "bulk_insert_mappings") + ROWS),
    ("", "t = session.begin()\n    t.close()", ENDS.format("t")),
    ("", "ctx.t = session.begin()\n    made(ctx.t)\n    ctx.t.close()", BEGINS.format("session.begin()")),
    (BEGUN.format("return s.begin()"), CALLED, RESULT),
    (BEGUN.format("return s.begin() if s else None"), CALLED, RESULT),
    (BEGUN.format("return engine.begin()"), CALLED, RESULT),
    (BEGUN.format("t = s.begin()\n    return t"), CALLED, RESULT),
    (BEGUN.format("return (1, s.begin())"), "with begun(session)[1]:\n        print()", RESULT),
    (BEGUN.format("return s.begin()"), "begun(session).__enter__()", RESULT),
    # what ends it by hand is awaited, and what does not start it, starts it
    (
        (
            f"from fastapi import Depends\n{BEGUN.format('return s.begin()')}"
            "async def ends(t=Depends(begun)):\n    t.commit()\n"
        ),
        "print()",
        START_RESULT.format("commit"),
    ),
    ("", "ctx.t = await session.begin()\n    ctx.t.commit()", AWAITS.format("ctx.t.commit()")),
    (BEGUN_IN, CALLED, RESULT),
    ("", "t = await session.begin()\n    with t:\n        print()", STARTS.format("session.begin()")),
    ("", "ctx.t = await session.begin()\n    ctx.t.close()", ENDS.format("ctx.t")),
    ("", "ctx.t = await (await engine.connect()).begin()\n    ctx.t.close()", AWAITS.format("ctx.t.close()")),
    ("", "t = await session.begin()\n    t.__enter__()", BEGINS.format("session.begin()")),
    (
        "def end(c: Context):\n    c.t.commit()\n",
        "ctx.t = await session.begin()\n    end(ctx)",
        f"in an `async def`, {AWAITS.format('c.t.commit()')}",
    ),
]


@pytest.mark.parametrize(("helper", "body", "advice"), ADVICE)
def test_what_the_entries_advise(tmp_path: Path, helper: str, body: str, advice: str) -> None:
    """The advice names the code as it is once it is converted; each was carried out and run with SQLAlchemy."""
    project = convert_files(tmp_path, {"src/app/m.py": f"{MODULE}{helper}{BEFORE}{body}\n"})
    assert [entry.fix for entry in project.entries] == [advice]


def test_advice_for_code_that_nothing_runs(tmp_path: Path) -> None:
    """A function that is not converted, because nothing leads to it, has to be an ``async def`` first."""
    source = f"from sqlalchemy.ext.asyncio import AsyncSession\n{BEGUN.format('s.begin_nested()')}"
    project = convert_files(tmp_path, {"src/app/m.py": MODULE, "src/app/n.py": source})
    fix = "in an `async def`, write `await s.begin_nested()`: without it, nothing is begun"
    assert [(entry.code, entry.fix) for entry in project.entries] == [("CV032", fix)]


def test_advice_for_code_that_awaits_already(tmp_path: Path) -> None:
    """A call that is awaited has its parentheses and no second ``await``, and an ``async def`` needs no other one."""
    source = f"{MODULE}{AFTER}ctx.tx = session.begin()\n"
    [entry] = convert_files(tmp_path, {"src/app/m.py": source}).entries
    assert entry.message.endswith("an async context manager, and does not enter it with `async with`")
    assert entry.fix == BEGINS.format("session.begin()")
    source = f"{MODULE}{AFTER}(await session.connection()).detach()\n"
    [entry] = convert_files(tmp_path, {"src/app/m.py": source}).entries
    assert entry.message.startswith("`app.m.h` calls `(await session.connection()).detach`, and `AsyncConnection`")
    assert entry.fix == SYNC.format("(await session.connection())", "detach")


def test_what_the_entries_say(tmp_path: Path) -> None:
    """Each entry names the function, the code and what to do."""
    body = (
        "event.listen(session, 'after_commit', x)\n    event.remove(session, 'after_commit', x)\n"
        "    event.listen(factory, 'before_flush', x)\n    ctx.tx = session.begin()\n    db.bulk_save_objects([])\n"
        "    with maker() as s:\n        s.scalar(1)"
    )
    source = f"{MODULE}{BEFORE}{body}\n"
    project = convert_files(tmp_path, {"src/app/m.py": source})
    run = "lambda sync: sync.bulk_save_objects(...)"
    no_events = "which is async and has no events: SQLAlchemy raises"
    assert [(entry.code, entry.message, (entry.fix or "").partition(",")[0]) for entry in project.entries] == [
        (
            "CV072",
            f"`app.m.h` listens for `after_commit` on `session`, {no_events}",
            "call `kwik.database.after_commit(session",
        ),
        (
            "CV072",
            f"`app.m.h` removes a listener for `after_commit` on `session`, {no_events}",
            "drop it with the listener that `kwik.database.after_commit` takes the place of; for a listener that stays",
        ),
        (
            "CV030",
            f"`app.m.h` listens for `before_flush` on `factory`, {no_events}",
            "listen on the class `sqlalchemy.orm.Session`",
        ),
        (
            "CV032",
            "`app.m.h` has `session.begin()`, an async context manager, and does not enter it with `async with`",
            "start it with `await`",
        ),
        (
            "CV025",
            "`app.m.h` calls `db.bulk_save_objects`, and `AsyncSession` has no such method",
            f"call it on the sync one: `await db.run_sync({run})`; to change many rows",
        ),
        (
            "CV024",
            "`app.m.h` makes a sync session with `maker()`, and blocks the event loop when it uses it",
            "make an async session",
        ),
    ]
