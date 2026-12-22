"""Tests for the listeners of SQLAlchemy: on which object they are put, and which session their handlers use."""

from pathlib import Path

import pytest
from kwik_migrate.convert.analysis import Analysis
from kwik_migrate.convert.findings import OF_HANDLER

from .conftest import analyse_
from .snippets import ROUTE, blocked, copy_converted, source_analysis, text_at

IMPORTS = (
    "from sqlalchemy import Engine\nfrom sqlalchemy.event import listen, listens_for\nengine = create_engine(1)\n"
    "def log(*args): ...\n"
)
GOES = "session.flush()\n    create_session(engine).flush()\n"
"""It makes the engine an async one."""
ON = "event.listen({}, 'before_flush', log)\n"
SCRIPT = "def script():\n    "


def targets(analysis: Analysis) -> dict[str, str]:
    """Return the code of the targets that are async, each with its class."""
    return {text_at(analysis, site): cls for site, cls in analysis.listener_targets.items()}


# -- the targets of listeners ----------------------------------------------------------------------------------


@pytest.mark.parametrize(
    ("source", "target", "cls"),
    [
        (f"{ROUTE}{ON.format('session')}    {GOES}", "session", "AsyncSession"),
        (f"{ROUTE}{ON.format('ctx.session')}    {GOES}", "ctx.session", "AsyncSession"),
        (f"{ON.format('engine')}{ROUTE}{GOES}", "engine", "AsyncEngine"),
        (f"@listens_for(engine, 'begin')\ndef begun(c): ...\n{ROUTE}{GOES}", "engine", "AsyncEngine"),
        (f"{ROUTE}event.remove(target=session, identifier='x', fn=log)\n    {GOES}", "session", "AsyncSession"),
        (f"{ROUTE}for s in (session, ctx.session):\n        {ON.format('s')}    {GOES}", "s", "AsyncSession"),
        (
            f"{ROUTE}with engine.connect() as c:\n        {ON.format('c.engine')}        c.execute(1)\n    {GOES}",
            "c.engine",
            "AsyncEngine",
        ),
        (f"def install(e: Engine):\n    {ON.format('e')}install(engine)\n{ROUTE}{GOES}", "e", "AsyncEngine"),
        (f"def install(s):\n    {ON.format('s')}{ROUTE}install(session)\n    {GOES}", "s", "AsyncSession"),
        (f"def install(s: Session):\n    {ON.format('s')}{ROUTE}install(session)\n    {GOES}", "s", "AsyncSession"),
        (
            f"def put(e):\n    {ON.format('e')}def install(e: Engine):\n    put(e)\ninstall(engine)\n{ROUTE}{GOES}",
            "e",
            "AsyncEngine",
        ),
        (
            f"def install(s):\n    {ON.format('s')}{ROUTE}install(session)\n    install(ctx.session)\n    {GOES}",
            "s",
            "AsyncSession",
        ),
        (
            (
                "class Log:\n    def __init__(self, e):\n        self.e = e\n    def install(self):\n"
                f"        {ON.format('self.e')}Log(engine).install()\n{ROUTE}{GOES}"
            ),
            "self.e",
            "AsyncEngine",
        ),
        (
            (
                "class Log:\n    def __init__(self, e: Engine):\n        self.e = e\n"
                f"        {ON.format('self.e')}Log(engine)\n{ROUTE}{GOES}"
            ),
            "self.e",
            "AsyncEngine",
        ),
    ],
)
def test_an_async_target(tmp_path: Path, source: str, target: str, cls: str) -> None:
    """The listener belongs on the sync object inside it, where every caller in sight gives an async one."""
    a = source_analysis(tmp_path, f"{IMPORTS}{source}")
    assert targets(a) == {target: cls}
    assert blocked(a) == []


@pytest.mark.parametrize(
    "source",
    [
        f"{ON.format('eng')}{ROUTE}{GOES}",
        f"{ON.format('Session')}{ON.format('Engine')}{ROUTE}{GOES}",
        f"def install(e: Engine):\n    {ON.format('e')}install(eng)\n{ROUTE}{GOES}",
        f"def install(s: Session):\n    {ON.format('s')}{SCRIPT}install(Session(eng))\n{ROUTE}{GOES}",
        f"def install(s):\n    {ON.format('s')}{ROUTE}{GOES}",
        f"{ROUTE}{ON.format('session.sync_session')}    {ON.format('session.get_bind()')}    {GOES}",
        f"{ROUTE}s = session\n    if ctx:\n        s = session.sync_session\n    {ON.format('s')}    {GOES}",
    ],
)
def test_a_sync_target(tmp_path: Path, source: str) -> None:
    """The listener is right where it is."""
    a = source_analysis(tmp_path, f"{IMPORTS}{source}")
    assert (a.listener_targets, blocked(a)) == ({}, [])


@pytest.mark.parametrize(
    ("source", "member"),
    [
        (
            f"def install(e: Engine):\n    {ON.format('e')}install(engine)\ninstall(eng)\n{ROUTE}{GOES}",
            "getattr(e, 'sync_engine', e)",
        ),
        (
            f"def install(s):\n    {ON.format('s')}{SCRIPT}install(Session(eng))\n{ROUTE}install(session)\n    {GOES}",
            "getattr(s, 'sync_session', s)",
        ),
        (
            (
                f"def install(s: Session):\n    {ON.format('s')}{SCRIPT}install(Session(eng))\n"
                f"{ROUTE}install(session)\n    {GOES}"
            ),
            "getattr(s, 'sync_session', s)",
        ),
        (
            f"def install(s):\n    {ON.format('s')}{ROUTE}install(session)\n    install(ctx.state)\n    {GOES}",
            "getattr(s, 'sync_session', s)",
        ),
        (
            f"def install(s):\n    {ON.format('s')}made(install)\n{ROUTE}install(session)\n    {GOES}",
            "getattr(s, 'sync_session', s)",
        ),
        (
            f"def install(s):\n    {ON.format('s')}def script(x):\n    install(x)\n{ROUTE}install(session)\n    {GOES}",
            "getattr(s, 'sync_session', s)",
        ),
        (
            f"{ROUTE}for s in (session, Session(eng)):\n        {ON.format('s')}    {GOES}",
            "getattr(s, 'sync_session', s)",
        ),
        (f"{ROUTE}bind = session.bind\n    {ON.format('bind')}    {GOES}", "session.get_bind()"),
        (
            f"def install(e):\n    {ON.format('e')}{ROUTE}install(session.bind)\n    {GOES}",
            "session.get_bind()",
        ),
    ],
)
def test_a_target_that_is_not_certain(tmp_path: Path, source: str, member: str) -> None:
    """One finding at the listener says what is right for either object."""
    a = source_analysis(tmp_path, f"{IMPORTS}{source}")
    assert a.listener_targets == {}
    [item] = [item for item in a.blocked if item.code == "CV030"]
    assert text_at(a, item.site).startswith("event.listen(")
    assert item.fix is not None
    assert member in item.fix


def test_a_handler_that_uses_the_engine_of_a_module(tmp_path: Path) -> None:
    """The finding has the fix of the others."""
    handler = "@event.listens_for(engine, 'connect')\ndef write(c, r):\n    engine.connect()\n"
    a = source_analysis(tmp_path, f"{IMPORTS}{handler}{ROUTE}{GOES}")
    assert blocked(a) == [("engine.connect()", "CV030")]
    assert "`c`" in (a.blocked[0].fix or "")


@pytest.mark.parametrize("code", [ON.format("session").strip(), "Base.metadata.create_all(session.connection())"])
def test_a_session_that_a_lambda_gets(tmp_path: Path, code: str) -> None:
    """The one that ``run_sync`` gives has the name of the async one around it."""
    route = ROUTE.replace("def route", "async def route")
    source = f"from app.models import Base\n{route}await session.run_sync(lambda session: {code})\n    {GOES}"
    a = source_analysis(tmp_path, f"{IMPORTS}{source}")
    assert (a.listener_targets, blocked(a)) == ({}, [])


def test_the_annotation_of_a_target(tmp_path: Path) -> None:
    """The engine that every caller gives is async, and so is what the parameter says."""
    source = f"def install(e: Engine):\n    {ON.format('e')}install(engine)\n{ROUTE}{GOES}"
    assert source_analysis(tmp_path, f"{IMPORTS}{source}").retyped_functions["app.m.install"] == ("e",)


def test_code_on_the_sync_side_of_a_shared_engine(tmp_path: Path) -> None:
    """A script gets an engine of its own, as the finding for it says, so its listeners are left."""
    kept = f"from app.m import engine\n{ON.format('engine')}def script():\n    {ON.format('engine')}"
    task = f"from celery import shared_task\n@shared_task\ndef task():\n    {ON.format('engine')}"
    a = source_analysis(tmp_path, f"{IMPORTS}{task}{ROUTE}{GOES}", kept=kept)
    assert a.listener_targets == {}
    assert {code for _, code in blocked(a)} == {"CV020"}


def test_the_findings_stay_in_the_next_run(tmp_path: Path) -> None:
    """The conversion changes nothing about them."""
    source = f"def install(e: Engine):\n    {ON.format('e')}install(engine)\ninstall(eng)\n{ROUTE}{GOES}"
    a = source_analysis(tmp_path, f"{IMPORTS}{source}")
    again = analyse_(copy_converted(a, tmp_path / "again"))
    assert blocked(again) == blocked(a) == [("event.listen(e, 'before_flush', log)", "CV030")]


# -- the session that a handler uses ---------------------------------------------------------------------------

AUDIT = (
    "class Audit:\n    def __init__(self, session: Session):\n        self.session = session\n"
    "        event.listen(session, 'before_commit', self.write)\n    def write(self, s):\n        {}.execute(1)\n"
    "    def go(self):\n        self.session.commit()\n"
)


@pytest.mark.parametrize(
    ("source", "call"),
    [
        (
            (
                f"{ROUTE}@event.listens_for(session, 'before_commit')\n    def write(s):\n        session.execute(1)\n"
                f"    {GOES}"
            ),
            "session.execute(1)",
        ),
        (
            (
                f"{ROUTE}def write(s):\n        session.execute(1)\n    event.listen(session, 'before_commit', write)\n"
                f"    {GOES}"
            ),
            "session.execute(1)",
        ),
        (f"{AUDIT.format('self.session')}{ROUTE}Audit(session).go()\n", "self.session.execute(1)"),
        (
            (
                f"def add(db: Session):\n    db.execute(1)\n{ROUTE}@event.listens_for(session, 'before_commit')\n"
                f"    def write(s):\n        add(session)\n    {GOES}"
            ),
            "add(session)",
        ),
        (
            (
                f"def add(db: Session):\n    db.execute(1)\n{ROUTE}@event.listens_for(session, 'before_commit')\n"
                f"    def write(s):\n        add(session)\n    {GOES}    add(session)\n"
            ),
            "add(session)",
        ),
    ],
)
def test_a_handler_that_uses_the_session_around_it(tmp_path: Path, source: str, call: str) -> None:
    """That one is async, and nothing awaits in a handler: it has to use the session that it is given."""
    a = source_analysis(tmp_path, source)
    [item] = a.blocked
    assert (text_at(a, item.site), item.code) == (call, "CV030")
    assert item.fix is not None
    assert "`s`" in item.fix


def audit(parameter: str, target: str, handler: str, write: str = "...") -> str:
    """Return a class whose object keeps what it gets, and calls its method ``fire`` before each commit."""
    name = parameter.partition(":")[0]
    return (
        f"class Audit:\n    def __init__(self, {parameter}):\n        self.{name} = {name}\n"
        f"        event.listen({target}, 'before_commit', self.fire)\n    def fire(self, s):\n        {handler}\n"
        f"    def write(self, n=1):\n        {write}\n"
    )


OWN, OF_CONTEXT = "self.session.execute(1)", "self.ctx.session.execute(1)"
ADD = "def add(db: Session):\n    db.execute(1)\n"


@pytest.mark.parametrize(
    ("source", "given", "call"),
    [
        # a method that the handler calls uses the session, also through another one
        (audit("session: Session", "session", "self.write()", OWN), "session", OWN),
        (
            f"{audit('session: Session', 'session', 'self.write()', 'self.n()')}    def n(self):\n        {OWN}\n",
            "session",
            OWN,
        ),
        # nothing but the call says what the object has
        (audit("session", "session", OWN), "session", OWN),
        (audit("session", "session", "self.write()", OWN), "session", OWN),
        # the session is that of another object
        (audit("ctx: Context", "ctx.session", OF_CONTEXT), "ctx", OF_CONTEXT),
        (audit("ctx: Context", "ctx.session", "self.write()", OF_CONTEXT), "ctx", OF_CONTEXT),
        # another function gets it
        (f"{ADD}{audit('session: Session', 'session', 'add(self.session)')}", "session", "add(self.session)"),
    ],
)
def test_a_handler_whose_object_has_the_session(tmp_path: Path, source: str, given: str, call: str) -> None:
    """One finding where it is used says to use the one that SQLAlchemy gives the handler."""
    a = source_analysis(tmp_path, f"{source}{ROUTE}Audit({given})\n    session.commit()\n")
    [item] = a.blocked
    assert (text_at(a, item.site), item.code, item.reason) == (call, "CV030", OF_HANDLER)
    assert item.fix is not None
    assert "`s`" in item.fix


def test_a_handler_that_starts_a_coroutine(tmp_path: Path) -> None:
    """What a method awaits already is no matter of the handler that calls it."""
    source = audit("session: Session", "session", "asyncio.create_task(self.write())", f"await {OWN}")
    source = source.replace("def write", "async def write")
    a = source_analysis(tmp_path, f"{source}{ROUTE}Audit(session)\n    session.commit()\n")
    assert OWN not in [text for text, _ in blocked(a)]


@pytest.mark.parametrize(
    ("use", "given"),
    [("s.execute(1)", "session"), ("self.write(s)", "session"), ("self.write(self.session)", "Session(eng)")],
)
def test_a_handler_whose_object_is_right(tmp_path: Path, use: str, given: str) -> None:
    """It uses the session of the event, also through another method, or its object has a sync one."""
    source = audit("session", "session", use, "n.execute(1)")
    a = source_analysis(tmp_path, f"{source}{ROUTE}Audit({given})\n    session.commit()\n")
    assert blocked(a) == []


def test_a_handler_that_follows_the_finding_for_a_coroutine(tmp_path: Path) -> None:
    """The function that the route awaits has a sync version for the handler."""
    source = (
        "def add(db: Session):\n    db.execute(1)\ndef add_now(db: Session):\n    db.execute(1)\n"
        f"{ROUTE}@event.listens_for(session, 'x')\n    def write(s):\n        add_now(s)\n    {GOES}    add(session)\n"
    )
    a = source_analysis(tmp_path, source)
    assert blocked(a) == []
    assert {"app.m.add", "app.m.route"} == a.to_async


@pytest.mark.parametrize(
    "source",
    [
        f"{ROUTE}@event.listens_for(session, 'before_commit')\n    def write(s):\n        s.execute(1)\n    {GOES}",
        f"{ROUTE}@event.listens_for(session, 'x')\n    def write(s: Session):\n        s.execute(1)\n    {GOES}",
        f"{AUDIT.format('s')}{ROUTE}Audit(session).go()\n",
        f"{AUDIT.format('self.session')}{SCRIPT}Audit(Session(eng)).go()\n",
        (
            f"{SCRIPT}session = Session(eng)\n    @event.listens_for(session, 'x')\n    def write(s):\n"
            "        session.execute(1)\n    session.commit()\n"
        ),
    ],
)
def test_a_handler_with_a_sync_session(tmp_path: Path, source: str) -> None:
    """The one that SQLAlchemy gives it, or one that stays sync."""
    assert blocked(source_analysis(tmp_path, source)) == []
