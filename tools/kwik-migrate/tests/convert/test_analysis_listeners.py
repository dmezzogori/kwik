"""Tests for the listeners of SQLAlchemy: on which object they are put, and which session their handlers use."""

from itertools import pairwise
from pathlib import Path

import pytest
from kwik_migrate.convert.analysis import Analysis
from kwik_migrate.convert.config import Config
from kwik_migrate.convert.findings import OF_HANDLER
from kwik_migrate.convert.manifest import Manifest
from kwik_migrate.convert.pipeline import convert
from kwik_migrate.report import Entry

from .conftest import analyse_, check_invariants, project
from .snippets import HEADER, KWIK, ROUTE, assert_nothing_left, blocked, copy_converted, source_analysis, text_at

IMPORTS = (
    "from sqlalchemy import Engine\nfrom sqlalchemy.event import listen, listens_for\nengine = create_engine(1)\n"
    "def log(*args): ...\n"
)
MANY = 40
"""More routes than kinds of values that a function is read for."""
GOES = "session.flush()\n    create_session(engine).flush()\n"
"""It makes the engine an async one."""
ON = "event.listen({}, 'before_flush', log)\n"
SCRIPT = "def script():\n    "
HEARS = (
    "class Log:\n    def __init__(self, e):\n        self.e = e\n    def __enter__(self):\n"
    f"        {ON.format('self.e')}    def __exit__(self, *_):\n        event.remove(self.e, 'before_flush', log)\n"
)
"""An object that listens for as long as ``with`` has it."""
EITHER = "e.sync_engine if hasattr(e, 'sync_engine') else e"
"""What a finding asks for, written out."""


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
        # what ``with`` enters
        (f"{HEARS}{ROUTE}with Log(engine):\n        {GOES}", "self.e", "AsyncEngine"),
        (f"{HEARS}kept = Log(engine)\n{ROUTE}with kept:\n        {GOES}", "self.e", "AsyncEngine"),
        (
            f"{HEARS.replace('(self, e)', '(self, e: Engine)')}{ROUTE}with Log(engine):\n        {GOES}",
            "self.e",
            "AsyncEngine",
        ),
        # a call that gives nothing leaves the parameter without an engine
        (
            f"def install(*, e: Engine = None):\n    {ON.format('e')}install(e=engine)\ninstall()\n{ROUTE}{GOES}",
            "e",
            "AsyncEngine",
        ),
        (
            f"def install(e=None):\n    {ON.format('e')}install(engine)\ninstall(None)\n{ROUTE}{GOES}",
            "e",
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
        f"def install(e):\n    {ON.format(EITHER)}install(engine)\ninstall(eng)\n{ROUTE}{GOES}",
        f"def install(e):\n    x = {EITHER}\n    {ON.format('x')}install(engine)\ninstall(eng)\n{ROUTE}{GOES}",
        f"def install(e: Engine):\n    {ON.format(EITHER)}install(engine)\n{ROUTE}{GOES}",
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
        # both sides reach it through another function
        (
            (
                f"def install(s: Session):\n    {ON.format('s')}def put(s: Session):\n    install(s)\n"
                f"{SCRIPT}put(Session(eng))\n{ROUTE}put(session)\n    {GOES}"
            ),
            "getattr(s, 'sync_session', s)",
        ),
        (
            (
                f"class Watch:\n    def __init__(self, db: Session):\n        {ON.format('db')}"
                f"def put(s: Session):\n    Watch(s)\n{SCRIPT}put(Session(eng))\n{ROUTE}put(session)\n    {GOES}"
            ),
            "getattr(db, 'sync_session', db)",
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
        # a function that nothing in sight calls has the session that it had, also when it uses the engine too
        (
            (
                f"def install(s):\n    {ON.format('s')}def use(e): ...\ndef job(s: Session):\n    use(engine)\n"
                f"    install(s)\n{ROUTE}install(session)\n    {GOES}"
            ),
            "getattr(s, 'sync_session', s)",
        ),
        (
            f"def install(n, e=None):\n    {ON.format('e')}install(1, engine)\ninstall(*made())\n{ROUTE}{GOES}",
            "getattr(e, 'sync_engine', e)",
        ),
        (
            f"{ROUTE}for s in (session, Session(eng)):\n        {ON.format('s')}    {GOES}",
            "getattr(s, 'sync_session', s)",
        ),
        # what ``with`` enters, with an engine of either kind
        (
            (
                f"{HEARS.partition('        event.remove')[0]}        ...\n"
                f"{SCRIPT}with Log(eng):\n        eng.connect()\n{ROUTE}with Log(engine):\n        {GOES}"
            ),
            "getattr(self.e, 'sync_engine', self.e)",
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


@pytest.mark.parametrize("levels", [0, 1, 2])
def test_a_target_with_many_callers(tmp_path: Path, levels: int) -> None:
    """Each of them gives an async session, through whatever other functions it calls."""
    names = ["install", *(f"by{level}" for level in range(levels))]
    helpers = "".join(f"def {two}(s):\n    {one}(s)\n    {one}(s)\n" for one, two in pairwise(names))
    route = ROUTE.replace("'/'", "'/{0}'").replace("def route", "def route{0}")
    routes = "".join(f"{route.format(number)}{names[-1]}(session)\n    session.flush()\n" for number in range(MANY))
    a = source_analysis(tmp_path, f"{IMPORTS}def install(s):\n    {ON.format('s')}{helpers}{routes}")
    assert targets(a) == {"s": "AsyncSession"}
    assert blocked(a) == []


@pytest.mark.parametrize(("given", "is_certain"), [("s, [a], b", True), ("s, a, (b, s)", True), ("a, s, b", False)])
def test_a_target_in_a_function_that_calls_itself(tmp_path: Path, given: str, *, is_certain: bool) -> None:
    """What it gives itself counts, and there may be no end of the values that it makes."""
    walk = f"def walk(s, a, b):\n    {ON.format('s')}    walk({given})\n    walk(s, b, [a])\n    walk(s, (a, b), a)\n"
    a = source_analysis(tmp_path, f"{IMPORTS}{walk}{ROUTE}walk(session, 1, session)\n    {GOES}")
    assert (targets(a), blocked(a) == []) == ({"s": "AsyncSession"} if is_certain else {}, is_certain)


@pytest.mark.parametrize("last", ["session", "ctx.state"])
def test_a_target_that_goes_around_a_circle(tmp_path: Path, last: str) -> None:
    """What comes to it only after several calls of the function by itself counts too."""
    walk = f"def walk(s, a, b, c):\n    {ON.format('s')}    walk(a, b, c, s)\n"
    a = source_analysis(tmp_path, f"{IMPORTS}{walk}{ROUTE}walk(session, session, session, {last})\n    {GOES}")
    is_certain = last == "session"
    assert (targets(a), blocked(a) == []) == ({"s": "AsyncSession"} if is_certain else {}, is_certain)


@pytest.mark.parametrize(
    ("given", "route", "found"), [("engine", "", {"s": "AsyncEngine"}), ("x", "install(session)\n    ", {})]
)
def test_a_target_that_a_circle_leads_to(tmp_path: Path, given: str, route: str, found: dict[str, str]) -> None:
    """Functions that only call each other are called from out of sight: what they get may be a sync session."""
    circle = f"def one(x: Session):\n    install({given})\n    two(x)\ndef two(x: Session):\n    one(x)\n"
    source = f"def install(s):\n    {ON.format('s')}{circle}{ROUTE}{route}{GOES}"
    a = source_analysis(tmp_path, f"{IMPORTS}{source}")
    assert targets(a) == found
    assert [code for _, code in blocked(a)] == ([] if found else ["CV030"])


TRACKER = f"class Tracker:\n    def __init__(self, s: Session):\n        {ON.format('s')}"


@pytest.mark.parametrize("given", ["Session(eng)", "sync_session"])
def test_a_target_that_a_test_gives_a_sync_session(tmp_path: Path, given: str) -> None:
    """The application gives an async one, so the finding says what is right for both."""
    files = {
        "src/app/m.py": f"{HEADER}{IMPORTS}{TRACKER}{ROUTE}Tracker(session)\n    {GOES}",
        "tests/test_m.py": f"{HEADER}from app.m import Tracker\ndef test_it(sync_session):\n    Tracker({given})\n",
    }
    a = analyse_(tmp_path, project(tmp_path, files))
    check_invariants(a)
    assert a.listener_targets == {}
    [item] = a.blocked
    assert item.code == "CV030"
    assert "getattr(s, 'sync_session', s)" in (item.fix or "")
    assert_nothing_left(a)


def test_a_target_beside_a_sync_session(tmp_path: Path) -> None:
    """What a test gives the function is not what the listener is put on."""
    files = {
        "src/app/m.py": f"{HEADER}{IMPORTS}def install(s: Session):\n    {ON.format('engine')}{ROUTE}{GOES}",
        "tests/test_m.py": f"{HEADER}from app.m import install\ndef test_it():\n    install(Session(eng))\n",
    }
    a = analyse_(tmp_path, project(tmp_path, files))
    assert targets(a) == {"engine": "AsyncEngine"}


@pytest.mark.parametrize("annotation", ["", ": sessionmaker"])
def test_a_session_factory_as_the_target(tmp_path: Path, annotation: str) -> None:
    """It has no sync object inside, so the finding names the class whose events every session has."""
    source = (
        f"from sqlalchemy.orm import sessionmaker\nLocal = create_session_factory(engine)\n"
        f"def track(f{annotation}):\n    {ON.format('f')}track(Local)\n{ROUTE}Local().commit()\n"
    )
    a = source_analysis(tmp_path, f"{IMPORTS}{source}")
    [item] = a.blocked
    assert (text_at(a, item.site), item.code) == ("event.listen(f, 'before_flush', log)", "CV030")
    assert item.fix is not None
    assert "`sqlalchemy.orm.Session`" in item.fix
    assert "sync_engine" not in item.fix


def test_a_handler_that_uses_the_engine_of_a_module(tmp_path: Path) -> None:
    """The finding has the fix of the others, in the next run as well."""
    handler = "@event.listens_for(engine, 'connect')\ndef write(c, r):\n    engine.connect()\n"
    a = source_analysis(tmp_path, f"{IMPORTS}{handler}{ROUTE}{GOES}")
    for found in (a, analyse_(copy_converted(a, tmp_path / "again"))):
        assert blocked(found) == [("engine.connect()", "CV030")]
        assert "`c`" in (found.blocked[0].fix or "")


def test_a_handler_in_a_method_that_nothing_calls(tmp_path: Path) -> None:
    """Nothing says that it runs in the event loop, also not the annotation that the first run has changed."""
    source = (
        "class Audit:\n    def __init__(self, session: Session):\n        self.session = session\n    def on(self):\n"
        "        def write(s):\n            self.session.execute(1)\n        event.listen(Session, 'x', write)\n"
        f"    def go(self):\n        self.session.flush()\n{ROUTE}Audit(session).go()\n    {GOES}"
    )
    a = source_analysis(tmp_path, f"{IMPORTS}{source}")
    assert a.retyped_functions["app.m.Audit.__init__"] == ("session",)
    assert blocked(a) == blocked(analyse_(copy_converted(a, tmp_path / "again"))) == []


def test_a_handler_that_needs_a_sync_engine(tmp_path: Path) -> None:
    """It cannot await ``run_sync`` either: what it is given is a sync one."""
    handler = "@event.listens_for(engine, 'connect')\ndef write(c, r):\n    Base.metadata.create_all(engine)\n"
    a = source_analysis(tmp_path, f"from app.models import Base\n{IMPORTS}{handler}{ROUTE}{GOES}")
    assert blocked(a) == [("Base.metadata.create_all(engine)", "CV030")]
    assert "use what the handler is given, `c`" in (a.blocked[0].fix or "")


@pytest.mark.parametrize("code", [ON.format("session").strip(), "Base.metadata.create_all(session.connection())"])
def test_a_session_that_a_lambda_gets(tmp_path: Path, code: str) -> None:
    """The one that ``run_sync`` gives has the name of the async one around it."""
    route = ROUTE.replace("def route", "async def route")
    source = f"from app.models import Base\n{route}await session.run_sync(lambda session: {code})\n    {GOES}"
    a = source_analysis(tmp_path, f"{IMPORTS}{source}")
    assert (a.listener_targets, blocked(a)) == ({}, [])


@pytest.mark.parametrize(
    ("result", "end", "changed"),
    [
        ("", "", ("e",)),
        (" -> Engine", "    return e\n", ("e", "return")),
        (" -> Engine", "    return eng\n", ("e",)),
    ],
)
def test_the_annotation_of_a_target(tmp_path: Path, result: str, end: str, changed: tuple[str, ...]) -> None:
    """The engine that every caller gives is async, and so is what the parameter says, and what is given back."""
    source = f"def install(e: Engine){result}:\n    {ON.format('e')}{end}install(engine)\n{ROUTE}{GOES}"
    assert source_analysis(tmp_path, f"{IMPORTS}{source}").retyped_functions["app.m.install"] == changed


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


def closure(parameter: str, handler: str, write: str = "self.session.execute(1)") -> str:
    """Return the same class with a handler that is defined in its constructor."""
    name = parameter.partition(":")[0]
    return (
        f"class Audit:\n    def __init__(self, {parameter}):\n        self.{name} = own = {name}\n"
        f"        @event.listens_for({'session' if name == 'session' else f'{name}.session'}, 'before_commit')\n"
        f"        def fire(s):\n            {handler}\n    def write(self):\n        {write}\n"
    )


OWN, OF_CONTEXT = "self.session.execute(1)", "self.ctx.session.execute(1)"
ADD = "def add(db: Session):\n    db.execute(1)\n"
LOG = (
    "class Log:\n    def __init__(self, session: Session):\n        self.session = session\n"
    f"    def add(self):\n        {OWN}\n"
)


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
        # a method of another object uses it
        (f"{LOG}{audit('log: Log', 'log.session', 'self.log.add()')}", "Log(session)", OWN),
        (f"{LOG}{audit('log: Log', 'log.session', 'self.write()', 'self.log.add()')}", "Log(session)", OWN),
        # the handler is defined in the constructor
        (closure("session", "self.write()"), "session", OWN),
        (closure("session", "self.session.execute(1)", "pass"), "session", OWN),
        (closure("session", "session.execute(1)", "pass"), "session", "session.execute(1)"),
        (closure("session", "own.execute(1)", "pass"), "session", "own.execute(1)"),
        # with an annotation, the call in it is the place
        (closure("session: Session", "self.write()"), "session", "self.write()"),
        (f"{LOG}{closure('log: Log', 'log.add()')}", "Log(session)", "log.add()"),
        (closure("session: Session", "(lambda: self.write())()"), "session", OWN),
    ],
)
def test_a_handler_whose_object_has_the_session(tmp_path: Path, source: str, given: str, call: str) -> None:
    """One finding where it is used says to use the one that SQLAlchemy gives the handler."""
    a = source_analysis(tmp_path, f"{source}{ROUTE}Audit({given})\n    session.commit()\n")
    [item] = a.blocked
    assert (text_at(a, item.site), item.code, item.reason) == (call, "CV030", OF_HANDLER)
    assert item.fix is not None
    assert "`s`" in item.fix


UNTYPED_LOG = LOG.replace(": Session", "")
AROUND = "def install(session{}):\n    @event.listens_for(session, 'before_commit')\n    def fire(s):\n        {}\n"
"""A function with a handler that sees its session."""
UNTYPED_ADD = "def add(db):\n    db.execute(1)\n"


def beside(handler: str, write: str = "...") -> str:
    """Return a class whose object gets a session and another object, and nothing says of which class that is."""
    return (
        "class Audit:\n    def __init__(self, session, log):\n        self.session = session\n"
        "        self.log = log\n        event.listen(session, 'before_commit', self.fire)\n"
        f"    def fire(self, s):\n        {handler}\n    def write(self):\n        {write}\n"
    )


@pytest.mark.parametrize("log", [LOG, UNTYPED_LOG])
@pytest.mark.parametrize(
    "source",
    [
        beside("self.log.add()"),
        beside("self.write()", "self.log.add()"),
        beside("log = self.log\n        log.add()"),
        AROUND.format(", log", "log.add()").replace("install", "Audit"),
        # other code runs the same method
        f"{beside('self.write()', 'self.log.add()')}    def go(self):\n        self.write()\n",
    ],
)
def test_a_handler_whose_object_no_annotation_names(tmp_path: Path, log: str, source: str) -> None:
    """What the call of the class gives it says which method runs, and which session that one uses."""
    use = "audit = Audit(session, Log(session))\n    " + ("audit.go()\n    " if "def go" in source else "")
    a = source_analysis(tmp_path, f"{log}{source}{ROUTE}{use}session.commit()\n")
    [item] = a.blocked
    assert (text_at(a, item.site), item.code, item.reason) == (OWN, "CV030", OF_HANDLER)
    assert item.holder == "app.m.Log.add"
    assert "fire` is given, `s`" in (item.fix or "")


@pytest.mark.parametrize("use", ["add(s)", "Log(s).add()"])
def test_a_handler_whose_parameter_has_an_annotation(tmp_path: Path, use: str) -> None:
    """What it is given is a sync session all the same, also where nothing else says what a function gets."""
    source = AROUND.format("", use).replace("fire(s)", "fire(s: Session)")
    a = source_analysis(tmp_path, f"{UNTYPED_ADD}{UNTYPED_LOG}{source}{ROUTE}install(session)\n    session.commit()\n")
    assert blocked(a) == []


@pytest.mark.parametrize(
    "other",
    [
        "@event.listens_for(Session, 'before_commit')\ndef right(s: Session):\n    Log(s).add()\n",
        f"{SCRIPT}Log(Session(eng)).add()\n",
    ],
)
@pytest.mark.parametrize("log", ["log", "log: Log"])
def test_a_handler_whose_object_other_code_makes_with_a_sync_session(tmp_path: Path, log: str, other: str) -> None:
    """The one of this handler has an async session all the same."""
    source = f"{LOG}    def put(self, db: Session):\n        db.execute(2)\n{other}"
    handler = beside("self.log.add()\n        self.log.put(s)").replace("session, log)", f"session, {log})")
    a = source_analysis(tmp_path, f"{source}{handler}{ROUTE}Audit(session, Log(session))\n    session.commit()\n")
    [item] = a.blocked
    assert (text_at(a, item.site), item.code, item.holder) == (OWN, "CV030", "app.m.Log.add")
    assert "the handler `app.m.Audit.fire` is given, `s`" in (item.fix or "")


@pytest.mark.parametrize(
    ("add", "handler", "given"),
    [
        (OWN, "self.log.add()", "Log(Session(eng))"),
        (OWN, "self.log.add()", "made(session)"),
        ("n.execute(1)", "self.log.add(s)", "Log(session)"),
        ("n.execute(1)", "self.write()", "Log(session)"),
    ],
)
@pytest.mark.parametrize("log", [LOG, UNTYPED_LOG])
def test_a_handler_whose_object_no_annotation_names_is_right(
    tmp_path: Path, log: str, add: str, handler: str, given: str
) -> None:
    """That one has a sync session, or gets that of the event, or no handler runs what uses it."""
    log = log.replace("def add(self)", "def add(self, n=1)").replace(OWN, add)
    source = f"{log}    def go(self):\n        self.add(self.session)\n{beside(handler)}"
    a = source_analysis(tmp_path, f"{source}{ROUTE}Audit(session, {given})\n    session.commit()\n")
    assert OF_HANDLER not in {item.reason for item in a.blocked}


ROWS = "class Rows:\n    def add(self, n, context: Context):\n        {}\nrows = Rows()\n"
USES_CONTEXT = ["context.session.execute(n)", "db = context.session\n        db.execute(n)"]


@pytest.mark.parametrize("use", USES_CONTEXT)
@pytest.mark.parametrize(
    "handler",
    [
        "rows.add(1, Context(session=s, user=None))",
        "rows.add(1, context=Context(session=s, user=self.ctx.user))",
        "own = Context(session=s, user=self.ctx.user)\n        rows.add(self.ctx.user, context=own)",
    ],
)
def test_a_handler_that_makes_a_context(tmp_path: Path, use: str, handler: str) -> None:
    """With the session that it is given, there is nothing to change."""
    source = f"{ROWS.format(use)}{audit('ctx: Context', 'ctx.session', handler)}"
    a = source_analysis(tmp_path, f"{source}{ROUTE}Audit(ctx)\n    ctx.session.commit()\n")
    assert blocked(a) == []


@pytest.mark.parametrize("use", USES_CONTEXT)
@pytest.mark.parametrize(
    ("handler", "call"),
    [
        ("rows.add(1, self.ctx)", "rows.add(1, self.ctx)"),
        ("own = self.ctx\n        rows.add(1, context=own)", "rows.add(1, context=own)"),
        ("rows.add(1, Context(session=self.ctx.session, user=None))", None),
        ("own = Context(session=self.ctx.session, user=None)\n        rows.add(1, own)", "rows.add(1, own)"),
        ("db = self.ctx.session\n        db.execute(1)", "db.execute(1)"),
    ],
)
def test_a_handler_that_gives_the_context_of_its_object(
    tmp_path: Path, use: str, handler: str, call: str | None
) -> None:
    """The entry is at the call in the handler, which has to give the session of the event."""
    source = f"{ROWS.format(use)}{audit('ctx: Context', 'ctx.session', handler)}"
    a = source_analysis(tmp_path, f"{source}{ROUTE}Audit(ctx)\n    ctx.session.commit()\n")
    [item] = a.blocked
    assert (text_at(a, item.site), item.code, item.holder) == (call or handler, "CV030", "app.m.Audit.fire")
    assert "`s`" in (item.fix or "")


def test_a_handler_that_makes_an_object_with_its_context(tmp_path: Path) -> None:
    """There is one finding, where the method of that object uses the session."""
    log = LOG.replace("session: Session", "ctx: Context").replace("self.session = session", "self.ctx = ctx")
    source = f"{log.replace(OWN, OF_CONTEXT)}{audit('ctx: Context', 'ctx.session', 'Log(self.ctx).add()')}"
    a = source_analysis(tmp_path, f"{source}{ROUTE}Audit(ctx)\n    ctx.session.commit()\n")
    assert blocked(a) == [(OF_CONTEXT, "CV030")]


@pytest.mark.parametrize(
    ("source", "call"),
    [
        (f"{ADD}{AROUND.format('', 'add(session)')}", "add(session)"),
        (f"{ADD}{AROUND.format(': Session', 'add(session)')}", "add(session)"),
        (f"{ADD}{AROUND.format('', 'own = session')}        add(own)\n", "add(own)"),
        # what the first run asks for in the place of the next one
        (f"{ADD.replace('Session', 'AsyncSession')}{AROUND.format('', 'add(session)')}", "add(session)"),
        (f"{UNTYPED_ADD}{AROUND.format('', 'add(session)')}", "db.execute(1)"),
        (f"{UNTYPED_ADD}{AROUND.format(': Session', 'add(session)')}", "db.execute(1)"),
        (f"{LOG}{AROUND.format('', 'Log(session).add()')}", "Log(session).add()"),
        (f"{LOG}{AROUND.format(': Session', 'Log(session).add()')}", "Log(session).add()"),
    ],
)
def test_a_handler_that_gives_the_session_around_it(tmp_path: Path, source: str, call: str) -> None:
    """One entry says to give what the handler is given, whatever the annotations say of the session."""
    imports = "from sqlalchemy.ext.asyncio import AsyncSession\n"
    a = source_analysis(tmp_path, f"{imports}{source}{ROUTE}install(session)\n    session.commit()\n")
    [item] = a.blocked
    assert (text_at(a, item.site), item.code, item.reason) == (call, "CV030", OF_HANDLER)
    assert "fire` is given, `s`" in (item.fix or "") or "the handler is given, `s`" in (item.fix or "")


def test_what_a_handler_and_other_code_give_a_session(tmp_path: Path) -> None:
    """That the other code gives it an async one comes first: the function is async after that."""
    source = f"{UNTYPED_ADD}{AROUND.format('', 'add(session)')}{ROUTE}install(session)\n    add(session)\n"
    a = source_analysis(tmp_path, f"{source}    session.commit()\n")
    assert blocked(a) == [("db.execute(1)", "CV022")]


OPTIONAL = [
    "db = session or self.session\n        db.execute(1)",
    "db = session if session is not None else self.session\n        db.execute(1)",
    "if session is None:\n            session = self.session\n        session.execute(1)",
]


@pytest.mark.parametrize(
    ("log", "use", "given", "found"),
    [
        *((log, use, "s", []) for log in (LOG, UNTYPED_LOG) for use in OPTIONAL),
        *((log, use, "", ["CV030"]) for log in (LOG, UNTYPED_LOG) for use in OPTIONAL),
    ],
)
def test_a_session_that_a_handler_may_give(tmp_path: Path, log: str, use: str, given: str, found: list[str]) -> None:
    """Without it, the method uses the async one of its object."""
    log = log.replace("def add(self)", "def add(self, session=None)").replace(OWN, use)
    source = f"{log}{beside(f'self.log.add({given})')}"
    a = source_analysis(tmp_path, f"{source}{ROUTE}Audit(session, Log(session))\n    session.commit()\n")
    assert [code for _, code in blocked(a)] == found


@pytest.mark.parametrize("use", OPTIONAL)
def test_a_session_that_a_handler_gives_a_method_of_its_object(tmp_path: Path, use: str) -> None:
    """It is the one that the method uses."""
    source = audit("session", "session", "self.write(s)", use).replace("write(self, n=1)", "write(self, session=None)")
    a = source_analysis(tmp_path, f"{source}{ROUTE}Audit(session)\n    session.commit()\n")
    assert blocked(a) == []


@pytest.mark.parametrize(
    "made",
    [
        "Audit(session)",
        "Audit(session, None)",
        "Audit(session, Log(session))",
        "Audit(session=session)",
    ],
)
@pytest.mark.parametrize("log", [LOG, UNTYPED_LOG])
def test_a_handler_whose_object_makes_what_it_is_not_given(tmp_path: Path, log: str, made: str) -> None:
    """A call that leaves the default leaves None."""
    source = beside("self.log.add()").replace("session, log)", "session, log=None)")
    source = f"{log}{source.replace('self.log = log', 'self.log = log or Log(session)')}"
    a = source_analysis(tmp_path, f"{source}{ROUTE}{made}\n    session.commit()\n")
    assert blocked(a) == [(OWN, "CV030")]


def test_a_handler_whose_object_has_a_context(tmp_path: Path) -> None:
    """The annotation of its class says that it is async, and no call does."""
    log = LOG.replace("session: Session", "ctx: Context").replace("self.session = session", "self.ctx = ctx")
    source = f"{log.replace(OWN, OF_CONTEXT)}{beside('self.log.add()')}"
    a = source_analysis(tmp_path, f"{source}{ROUTE}Audit(ctx.session, Log(ctx))\n    ctx.session.commit()\n")
    assert blocked(a) == [(OF_CONTEXT, "CV030")]


@pytest.mark.parametrize(
    ("write", "bound", "call"),
    [
        ("db: Session, s):\n    db.execute(1)", "session", "db.execute(1)"),
        ("s, db: Session):\n    db.execute(1)", "db=session", "db.execute(1)"),
        ("ctx: Context, s):\n    ctx.session.execute(1)", "ctx", "ctx.session.execute(1)"),
        ("ctx: Context, s):\n    rows.add(1, ctx)", "ctx", "rows.add(1, ctx)"),
        ("ctx: Context, s):\n    db = ctx.session\n    db.execute(1)", "ctx", "db.execute(1)"),
        ("n, s: Session):\n    s.execute(n)", "'x'", None),
        ("ctx: Context, s: Session):\n    s.execute(ctx.user.id)", "ctx", None),
        ("ctx: Context, s):\n    rows.add(1, Context(session=s, user=ctx.user))", "ctx", None),
        ("db: Session, s):\n    db.execute(1)", "Session(eng)", None),
    ],
)
def test_a_handler_that_partial_gives_a_session(tmp_path: Path, write: str, bound: str, call: str | None) -> None:
    """It is the one around the call of ``partial``, and not that of the event."""
    source = f"{ROWS.format(USES_CONTEXT[0])}def write({write}\n"
    use = f"event.listen(session, 'before_commit', partial(write, {bound}))\n"
    a = source_analysis(tmp_path, f"{source}{ROUTE}{use}    session.commit()\n")
    assert blocked(a) == ([] if call is None else [(call, "CV030")])
    assert all("`s`" in (item.fix or "") for item in a.blocked)


HOOKS = "class Loud(Audit):\n    def {}:\n        {}\n"


@pytest.mark.parametrize("parameter", ["session: Session", "session"])
@pytest.mark.parametrize(
    ("hook", "use", "found"),
    [
        ("fire(self, event_session)", OWN, [(OWN, "CV030")]),
        ("write(self)", OWN, [(OWN, "CV030")]),
        ("fire(self, event_session)", "event_session.execute(1)", []),
        ("other(self)", "pass", []),
    ],
)
def test_a_hook_that_a_subclass_overrides(
    tmp_path: Path, parameter: str, hook: str, use: str, found: list[tuple[str, str]]
) -> None:
    """The object may be one of the subclass, whose method runs then."""
    source = f"{audit(parameter, 'session', 'self.write()', 'pass')}{HOOKS.format(hook, use)}"
    a = source_analysis(tmp_path, f"{source}{ROUTE}Loud(session)\n    session.commit()\n")
    assert blocked(a) == found
    given = "`event_session`" if hook.startswith("fire") else "`s`"
    assert all(given in (item.fix or "") for item in a.blocked)


def test_a_handler_whose_object_has_a_coroutine(tmp_path: Path) -> None:
    """The route awaits the method, so what it does is right, and the call in the handler has a report of its own."""
    use = "Audit(session, Log(session))\n    Log(session).add()\n"
    a = source_analysis(tmp_path, f"{LOG}{beside('self.log.add()')}{ROUTE}{use}")
    assert "app.m.Log.add" in a.to_async
    assert blocked(a) == []


def test_a_handler_that_gives_what_needs_a_sync_session(tmp_path: Path) -> None:
    """It has one, and cannot await ``run_sync``."""
    source = f"def look(db):\n    sqlalchemy.inspect(db)\n{AROUND.format('', 'look(session)')}"
    a = source_analysis(tmp_path, f"{source}{ROUTE}install(session)\n    session.commit()\n")
    [item] = a.blocked
    assert (text_at(a, item.site), item.code) == ("sqlalchemy.inspect(db)", "CV030")
    assert "fire` is given, `s`" in (item.fix or "")


@pytest.mark.parametrize(
    "handler", ["Log(self.session).add()", "rows.add(1, Context(session=self.session, user=None))"]
)
def test_a_handler_of_an_object_that_a_dependency_makes(tmp_path: Path, handler: str) -> None:
    """No call in sight says which session it has, and its annotation does."""
    source = f"{LOG}{ROWS.format(USES_CONTEXT[0])}{audit('session: Session', 'session', handler)}"
    route = "@router.get('/')\ndef route(audit: Audit = Depends()):\n    audit.session.commit()\n"
    assert (handler, "CV030") in blocked(source_analysis(tmp_path, f"{source}{route}"))


@pytest.mark.parametrize("parameter", ["session: Session", "session"])
@pytest.mark.parametrize(
    "handler",
    [
        "Log(self.session).add()",
        "log = Log(self.session)\n        log.add()",
        "rows.add(1, Context(session=self.session, user=None))",
    ],
)
def test_a_handler_that_makes_an_object_with_its_session(tmp_path: Path, parameter: str, handler: str) -> None:
    """Nothing else makes one, so nothing but the handler says which session it has."""
    source = f"{LOG}{ROWS.format(USES_CONTEXT[0])}{audit(parameter, 'session', handler)}"
    a = source_analysis(tmp_path, f"{source}{ROUTE}Audit(session)\n    session.commit()\n")
    [item] = a.blocked
    assert (text_at(a, item.site), item.code) == (handler.rpartition("  ")[2], "CV030")
    assert "`s`" in (item.fix or "")


@pytest.mark.parametrize("handler", ["add(self, s)", "add(self.log, s)", "add(self.session.info, s)"])
def test_a_handler_that_gives_its_own_session_and_more(tmp_path: Path, handler: str) -> None:
    """What else it gives is no session."""
    source = f"def add(n, db: Session):\n    db.execute(n)\n{UNTYPED_LOG}{beside(handler)}"
    a = source_analysis(tmp_path, f"{source}{ROUTE}Audit(session, Log(session))\n    session.commit()\n")
    assert blocked(a) == []


@pytest.mark.parametrize("annotation", ["", ": Session"])
def test_a_handler_that_uses_the_sync_session_in_a_variable(tmp_path: Path, annotation: str) -> None:
    """The variable is another session by the time that the handler runs."""
    source = AROUND.format(annotation, "session.execute(1)").replace(
        "    @event", "    session = session.sync_session\n    @event"
    )
    a = source_analysis(tmp_path, f"{source}{ROUTE}install(session)\n    session.commit()\n")
    assert blocked(a) == []


def test_the_handler_of_a_method_of_another_object(tmp_path: Path) -> None:
    """The finding is in the method, so it names the handler that is given the session."""
    source = f"{LOG}{audit('log: Log', 'log.session', 'self.log.add()')}"
    a = source_analysis(tmp_path, f"{source}{ROUTE}Audit(Log(session))\n    session.commit()\n")
    [item] = a.blocked
    assert item.holder == "app.m.Log.add"
    assert "the handler `app.m.Audit.fire` is given, `s`" in (item.fix or "")


def test_a_handler_that_starts_a_coroutine(tmp_path: Path) -> None:
    """What a method awaits already is no matter of the handler that calls it."""
    source = audit("session: Session", "session", "asyncio.create_task(self.write())", f"await {OWN}")
    source = source.replace("def write", "async def write")
    a = source_analysis(tmp_path, f"{source}{ROUTE}Audit(session)\n    session.commit()\n")
    assert OWN not in [text for text, _ in blocked(a)]


@pytest.mark.parametrize(
    ("use", "given"),
    [
        ("s.execute(1)", "session"),
        ("self.write(s)", "session"),
        ("self.write(self.session)", "Session(eng)"),
        ("Log(s).add()", "session"),
        ("log = Log(s)\n        log.add()", "session"),
    ],
)
def test_a_handler_whose_object_is_right(tmp_path: Path, use: str, given: str) -> None:
    """It uses the session of the event, also through another method or object, or its object has a sync one."""
    source = f"{LOG}{audit('session', 'session', use, 'n.execute(1)')}"
    a = source_analysis(tmp_path, f"{source}{ROUTE}Audit({given})\n    Log(session)\n    session.commit()\n")
    assert blocked(a) == []


def test_a_method_that_a_handler_uses_with_its_own_session(tmp_path: Path) -> None:
    """Other code gives it an async one, and its finding is about that code."""
    log = f"{LOG.replace(': Session', '')}    def go(self):\n        self.add()\n"
    source = f"{log}{audit('session: Session', 'session', 'Log(s).add()')}"
    a = source_analysis(tmp_path, f"{source}{ROUTE}Audit(session)\n    Log(session).go()\n    session.commit()\n")
    [item] = a.blocked
    assert (text_at(a, item.site), item.code) == (OWN, "CV022")


def test_a_handler_whose_parameter_has_the_name_of_the_session_around_it(tmp_path: Path) -> None:
    """It uses the one that it is given."""
    source = (
        "def install(session):\n    @event.listens_for(session, 'x')\n    def fire(session):\n"
        "        session.execute(1)\n"
    )
    assert blocked(source_analysis(tmp_path, f"{source}{ROUTE}install(session)\n    session.commit()\n")) == []


@pytest.mark.parametrize(
    "source", [audit("log", "log.session", "self.log.add()"), closure("log", "log.add()"), closure("log", "own.add()")]
)
def test_a_handler_with_another_object_that_has_a_sync_session(tmp_path: Path, source: str) -> None:
    """What it writes goes where it went before."""
    a = source_analysis(tmp_path, f"{LOG}{source}{SCRIPT}Audit(Log(Session(eng)))\n{ROUTE}session.commit()\n")
    assert blocked(a) == []


@pytest.mark.parametrize(
    ("parameters", "given"),
    [
        ("mapper, connection, target", "connection"),
        ("mapper, conn, target", "conn"),
        ("_mapper, _connection, target", "_connection"),
        ("dbapi_connection, record", "dbapi_connection"),
        ("flush, session_, instances", "session_"),
        ("a, b", "a"),
        ("", "session"),
    ],
)
def test_what_a_handler_is_told_to_use(tmp_path: Path, parameters: str, given: str) -> None:
    """It is the parameter that is a session or a connection by its name, else the first one."""
    source = f"{ROUTE}@event.listens_for(session, 'x')\n    def write({parameters}):\n        session.execute(1)\n"
    a = source_analysis(tmp_path, f"{source}    {GOES}")
    [item] = a.blocked
    assert f"`{given}`" in (item.fix or "")


@pytest.mark.parametrize(
    ("parameters", "bound"), [("db, s", "session"), ("s, db", "db=session"), ("n, db, s", "1, session")]
)
def test_what_a_handler_with_bound_arguments_is_told_to_use(tmp_path: Path, parameters: str, bound: str) -> None:
    """It is what SQLAlchemy gives it, and not what ``partial`` does."""
    source = f"def write({parameters}):\n    db.execute(1)\n"
    use = f"event.listen(session, 'before_commit', partial(write, {bound}))\n"
    a = source_analysis(tmp_path, f"{source}{ROUTE}{use}    {GOES}")
    [item] = a.blocked
    assert "`s`" in (item.fix or "")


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


# -- handlers that a function of the project gives to ``event.listen`` ------------------------------------------

ADDS = (
    "def add(target, fn):\n    event.listen(target, '{}', fn)\n"
    "def on(fn):\n    event.listen(Session, '{}', fn)\n    return fn\n"
)
HANDLES = f"def handle(s, *_):\n    {KWIK}\n"


def entries_of(tmp_path: Path, source: str) -> list[Entry]:
    """Return all entries of the conversion of a module ``app.m``, whose analysis has been checked."""
    source_analysis(tmp_path, source)
    return convert(tmp_path, Config.load(tmp_path), Manifest.load()).entries


@pytest.mark.parametrize(
    "source",
    [
        f"@on\n{HANDLES}",
        f"{HANDLES}add(Session, handle)\n",
        f"{HANDLES}add(Session, partial(handle, x=1))\n",
        f"{HANDLES}def go(session: Session):\n    session.flush()\n    add(session, handle)\n{ROUTE}go(session)\n",
    ],
)
def test_a_handler_behind_a_function_of_the_project(tmp_path: Path, source: str) -> None:
    """SQLAlchemy calls it without awaiting it, so it stays sync, and what it cannot await has the entry."""
    [entry] = entries_of(tmp_path, f"{ADDS.replace('{}', 'before_flush')}{source}")
    assert (entry.code, "it is an event handler of SQLAlchemy" in entry.message) == ("CV030", True)


@pytest.mark.parametrize(
    "source",
    [
        f"{HANDLES}{ROUTE}add(session, handle)\n    session.flush()\n",
        (
            f"{ROUTE}session.flush()\n    def here(fn):\n        event.listen(session, 'after_commit', fn)\n"
            f"    @here\n    def handle(s):\n        {KWIK}\n"
        ),
    ],
)
def test_a_listener_of_a_commit_behind_a_function_of_the_project(tmp_path: Path, source: str) -> None:
    """What takes the place of the listener takes a coroutine function too, so nothing is said of the handler."""
    entries = entries_of(tmp_path, f"{ADDS.replace('{}', 'after_commit')}{source}")
    assert [entry.code for entry in entries] == ["CV072"]


def test_a_handler_that_uses_the_session_of_the_event(tmp_path: Path) -> None:
    """It gets the sync one, and is right."""
    source = f"def handle(s: Session, *_):\n    s.scalar(1)\n{ROUTE}session.flush()\n    add(session, handle)\n"
    assert entries_of(tmp_path, f"{ADDS.replace('{}', 'before_flush')}{source}") == []
