"""Tests for call resolution: what the target of a call provably is."""

import time
from pathlib import Path

import libcst
import pytest
from kwik_migrate.convert.manifest import Manifest
from kwik_migrate.convert.resolve import Resolved, Unresolved, resolve_call, run_sync_callback
from kwik_migrate.convert.symbols import SymbolIndex

from tests.conftest import write

from .conftest import FIXTURES, build, calls_in, last_call, project, resolve_in, resolve_snippet, symbol_row

AUTOCRUD = "kwik.crud.autocrud.AutoCRUD"
CHAIN = 40
RING = 10
CHAIN_SECONDS = 1.0  # one path at a time, this never ends
SESSION, ENGINE, CONNECTION = "AsyncSession", "AsyncEngine", "AsyncConnection"
STORE = (
    "class Store:\n    def __init__(self, a=None): ...\n    def get(self, i): ...\n"
    "    @staticmethod\n    def make(): ...\n    @classmethod\n    def load(cls): ...\n"
)


@pytest.mark.parametrize(
    ("snippet", "where", "expected"),
    [
        # A method is named in the class that defines it.
        ("crud_users.get(entity_id=1, context=ctx)", None, Resolved(f"{AUTOCRUD}.get", "kwik")),
        ("cu.get(entity_id=1, context=ctx)", None, Resolved(f"{AUTOCRUD}.get", "kwik")),
        ("crud.books.get(entity_id=1, context=ctx)", None, Resolved(f"{AUTOCRUD}.get", "kwik")),
        ("crud.shelves.get_shelf(context=ctx, shelf_id=1)", None, Resolved("app.crud.shelves.get_shelf", "project")),
        ("context.session.execute(stmt)", None, Resolved("execute", "session_awaitable")),
        ("context.session.add(obj)", None, Resolved("add", "session_sync")),
        ("s = create_session(engine)\ns.commit()", None, Resolved("commit", "session_awaitable")),
        (
            "super().create(obj_in=o, context=c)",
            "app.crud.books.BooksCRUD.create",
            Resolved(f"{AUTOCRUD}.create", "kwik"),
        ),
        ("self._store.get(sid)", "app.services.Svc.m", Resolved("app.auth.Store.get", "project")),
        ("handler.process(x)", None, Unresolved("process")),
    ],
)
def test_resolution(snippet: str, where: str | None, expected: Resolved | Unresolved, convert_index: Path) -> None:
    """Each kind of trusted receiver is resolved, and an unknown one is not."""
    assert resolve_snippet(convert_index, snippet, where) == expected


def test_owner_is_not_compared() -> None:
    """``owner`` tells the SQLAlchemy classes apart without being part of the identity of a target."""
    with_owner = Resolved("execute", "session_awaitable", SESSION)
    assert with_owner == Resolved("execute", "session_awaitable")
    assert with_owner != Resolved("execute", "session_sync", SESSION)


AWAITABLE = Resolved("flush", "session_awaitable")
STAYS_SYNC = Resolved("flush", "session_sync")
OTHER = "import sqlalchemy\nengine = sqlalchemy.create_engine('x')\n"
SESSION_HEADER = (
    "import sqlalchemy as sa\nimport sqlalchemy.orm\nimport kwik.dependencies\n"
    "from typing import Any\n"
    "from sqlalchemy import Connection, Engine, create_engine as sa_create_engine\n"
    "from sqlalchemy.orm import Session, sessionmaker\nfrom sqlalchemy.orm.session import Session as Deep\n"
    "from sqlalchemy.ext.asyncio import AsyncConnection, AsyncEngine, AsyncSession\n"
    "from sqlalchemy.ext.asyncio.session import AsyncSession as DeepAsync\n"
    "from kwik.crud import Context, UserCtx, NoUserCtx, MaybeUserCtx\n"
    "from kwik.database import (KwikAsyncSession, create_async_engine, create_async_session, create_engine,\n"
    "    create_session, create_session_factory, session_scope, async_session_scope)\n"
    "from kwik.dependencies import ApiKeyContext, NoUserContext, UserContext, Session as Request\n"
    "from vendor import make\n"
    "from kwik.testing.fixtures import rolled_back_session\nfrom vendor import made, vendor_scope\n"
    "from app import other\nfrom app.other import engine as imported\n"
    "sa_engine = sa_create_engine('x')\nrenamed = sa_engine\nkwik_engine = create_engine(make())\n"
    "noted: Session = make()\n"
    "class Db:\n    engine = sa.create_engine('x')\n"
    "class Thing: ...\nclass Odd(make(), AsyncSession): ...\n"
    "shared = create_session(make())\nshared_async = create_async_session(make())\n"
    "class Mine(Session): ...\n"
    "class Own(KwikAsyncSession):\n"
    "    flush = make()\n    def refresh(self, x): ...\n    def m(self):\n        super().commit()\n"
    "class Repo:\n"
    "    declared: Session\n"
    "    def __init__(self, session: Session, engine, other):\n"
    "        self.session = session\n        self.opened = create_session(engine)\n        self.other = other\n"
    "        local = create_session(engine)\n        self.local = local\n        self.none = None\n"
)


@pytest.mark.parametrize(
    ("signature", "body", "expected", "owner"),
    [
        *(
            (f"s: {name}", "s.execute(q)", Resolved("execute", "session_awaitable"), SESSION)
            for name in (
                *("Session", "Deep", "sa.orm.Session", "AsyncSession", "DeepAsync", "KwikAsyncSession", "Request"),
                *("kwik.dependencies.Session", "Session | None", "'Session'"),
            )
        ),
        *(
            (f"c: {name}", "c.session.execute(q)", Resolved("execute", "session_awaitable"), SESSION)
            for name in (
                *("Context", "UserCtx", "NoUserCtx", "MaybeUserCtx"),
                *("UserContext", "NoUserContext", "ApiKeyContext"),
            )
        ),
        ("c: UserCtx", "s = c.session\ns.flush()", Resolved("flush", "session_awaitable"), SESSION),
        ("ctx: UserCtx | NoUserCtx", "ctx.session.flush()", Resolved("flush", "session_awaitable"), SESSION),
        ("ctx: Any", "ctx.session.flush()", Unresolved("flush"), None),
        ("ctx: Thing | UserCtx", "ctx.session.flush()", Unresolved("flush"), None),
        ("context: 'Missing'", "context.session.flush()", Unresolved("flush"), None),
        ("", "ctx = make()\nctx.session.flush()", Unresolved("flush"), None),
        ("ctx", "ctx = ctx or make()\nctx.session.flush()", Unresolved("flush"), None),
        ("ctx", "ctx.session.flush()", Resolved("flush", "session_awaitable"), SESSION),
        ("context=None", "context.session.flush()", Resolved("flush", "session_awaitable"), SESSION),
        ("**context", "context.session.flush()", Unresolved("flush"), None),
        ("q", "for ctx in q:\n    ctx.session.flush()", Unresolved("flush"), None),
        ("q", "[ctx.session.flush() for ctx in q]", Unresolved("flush"), None),
        ("ctx", "def inner():\n    ctx.session.flush()", Resolved("flush", "session_awaitable"), SESSION),
        ("ctx: Repo", "ctx.other.flush()", Unresolved("flush"), None),
        ("ctx: Store", "ctx.session.flush()", Unresolved("flush"), None),
        ("other", "other.session.flush()", Unresolved("flush"), None),
        ("s: Session", "s.query(q)", Resolved("query", "session_unknown"), SESSION),
        ("s: Session", "s.begin()", Resolved("begin", "session_awaitable"), SESSION),
        ("s: Session", "s.__contains__(q)", Unresolved("__contains__"), None),
        ("", "from vendor import ctx\nctx.session.flush()", Unresolved("flush"), None),
        ("s: Session", "s.info.get(q)", Unresolved("get"), None),
        ("s: Session", "Session.object_session(q)", Unresolved("object_session"), None),
        ("s: Session, e", "s = s or create_session(e)\ns.flush()", Resolved("flush", "session_awaitable"), SESSION),
        (
            "e, s: Session | None = None",
            "if s is None:\n    s = create_session(e)\ns.flush()",
            Resolved("flush", "session_awaitable"),
            SESSION,
        ),
        ("e", "s: Session = make(e)\ns.flush()", Resolved("flush", "session_awaitable"), SESSION),
        ("e", "s = make(e)\ns.flush()", Unresolved("flush"), None),
        ("e", "with create_session(e) as s:\n    s.flush()", Resolved("flush", "session_awaitable"), SESSION),
        ("e", "create_session(e).flush()", Resolved("flush", "session_awaitable"), SESSION),
        (
            "x",
            "with session_scope(session=x, commit=True) as s:\n    s.flush()",
            Resolved("flush", "session_awaitable"),
            SESSION,
        ),
        (
            "s: Session",
            "with session_scope(session=s) as s:\n    s.flush()",
            Resolved("flush", "session_awaitable"),
            SESSION,
        ),
        (
            "e",
            "s = create_session(e)\nwith session_scope(session=s) as s:\n    s.flush()",
            Resolved("flush", "session_awaitable"),
            SESSION,
        ),
        ("s: Session", "[s.flush() for _ in q]", Resolved("flush", "session_awaitable"), SESSION),
        ("s: Session", "def inner():\n    s.flush()", Resolved("flush", "session_awaitable"), SESSION),
        ("s: Session", "[s.flush() for s in q]", Unresolved("flush"), None),
        ("app", "with app.state.SessionLocal() as s:\n    s.flush()", Resolved("flush", "session_awaitable"), SESSION),
        ("f: sessionmaker", "with f() as s:\n    s.flush()", Resolved("flush", "session_awaitable"), SESSION),
        # A factory of kwik makes them async once it is rewritten, wherever it is called.
        ("", "shared.flush()", AWAITABLE, SESSION),
        ("", "shared_async.flush()", Resolved("flush", "session_awaitable"), SESSION),
        ("e", "with create_session_factory(e)() as s:\n    s.flush()", AWAITABLE, SESSION),
        # A session built by hand stays sync.
        ("e", "with Session(e) as s:\n    s.flush()", STAYS_SYNC, None),
        ("e", "with sessionmaker(e)() as s:\n    s.flush()", STAYS_SYNC, None),
        ("e", "with Mine(e) as s:\n    s.flush()", Unresolved("flush"), None),
        ("", "sa_engine.dispose()", Resolved("dispose", "session_sync"), None),
        ("", "s = create_session(sa_engine)\ns.commit()", Resolved("commit", "session_sync"), None),
        ("", "with create_session(sa_engine) as s:\n    s.commit()", Resolved("commit", "session_sync"), None),
        ("", "with create_session(Db.engine) as s:\n    s.commit()", Resolved("commit", "session_sync"), None),
        ("db: Db", "with db.engine.connect() as c:\n    c.commit()", Resolved("commit", "session_sync"), None),
        ("", "with create_session(other.engine) as s:\n    s.commit()", Resolved("commit", "session_sync"), None),
        ("", "with create_session(imported) as s:\n    s.commit()", Resolved("commit", "session_sync"), None),
        ("", "with create_session(renamed) as s:\n    s.commit()", Resolved("commit", "session_sync"), None),
        ("", "kwik_engine.dispose()", Resolved("dispose", "session_awaitable"), ENGINE),
        (
            "",
            "with create_session(kwik_engine) as s:\n    s.commit()",
            Resolved("commit", "session_awaitable"),
            SESSION,
        ),
        ("", "noted.flush()", Unresolved("flush"), None),
        (
            "e",
            "async with create_session_factory(e)() as s:\n    s.flush()",
            Resolved("flush", "session_awaitable"),
            SESSION,
        ),
        (
            "",
            "async with rolled_back_session(made) as s:\n    def inner():\n        s.flush()",
            Resolved("flush", "session_awaitable"),
            SESSION,
        ),
        ("e", "with vendor_scope(e) as s:\n    s.flush()", Unresolved("flush"), None),
        ("s: Odd", "s.flush()", Unresolved("flush"), None),
        ("s: Mine", "s.flush()", Unresolved("flush"), None),
        ("", "with session_scope(session=shared) as s:\n    s.flush()", AWAITABLE, SESSION),
        ("e", "s = create_session(e)\ndef inner():\n    s.flush()", AWAITABLE, SESSION),
        ("r: Repo", "r.session.flush()", Resolved("flush", "session_awaitable"), SESSION),
        ("r: Repo", "r.declared.flush()", Resolved("flush", "session_awaitable"), SESSION),
        ("r: Repo", "r.opened.flush()", AWAITABLE, SESSION),
        ("r: Repo", "r.local.flush()", AWAITABLE, SESSION),
        # Subclasses of an async class: their own members first.
        ("s: Own", "s.commit()", Resolved("commit", "session_awaitable"), SESSION),
        ("s: Own", "s.refresh(q)", Resolved("app.m.Own.refresh", "project"), None),
        ("s: Own", "s.flush()", Unresolved("flush"), None),
        # Engines and connections.
        ("e: AsyncEngine", "e.dispose()", Resolved("dispose", "session_awaitable"), ENGINE),
        ("e: AsyncEngine", "e.connect()", Resolved("connect", "session_awaitable"), ENGINE),
        ("e: AsyncEngine", "e.begin()", Resolved("begin", "session_sync"), ENGINE),
        ("c: AsyncConnection", "c.begin_twophase()", Resolved("begin_twophase", "session_sync"), CONNECTION),
        ("x", "e = create_engine(x)\ne.dispose()", Resolved("dispose", "session_awaitable"), ENGINE),
        (
            "x",
            "e = create_engine(x)\nwith e.begin() as c:\n    c.execute(q)",
            Resolved("execute", "session_awaitable"),
            CONNECTION,
        ),
        ("x", "create_engine(x).connect().execute(q)", Resolved("execute", "session_awaitable"), CONNECTION),
        ("s: Session", "c = s.connection()\nc.scalar(q)", Resolved("scalar", "session_awaitable"), CONNECTION),
        ("c: AsyncConnection", "c.scalar(q)", Resolved("scalar", "session_awaitable"), CONNECTION),
        (
            "e: AsyncEngine",
            "c = await e.connect()\nasync with c as d:\n    d.scalar(q)",
            Resolved("scalar", "session_awaitable"),
            CONNECTION,
        ),
        ("e: Engine", "e.dispose()", Unresolved("dispose"), None),
        ("c: Connection", "c.execute(q)", Unresolved("execute"), None),
        ("c: sa.Connection", "c.execute(q)", Unresolved("execute"), None),
        # An engine of SQLAlchemy's own factory stays sync, and so does what it gives.
        ("x", "e = sa_create_engine(x)\ne.dispose()", Resolved("dispose", "session_sync"), None),
        (
            "x",
            "e = sa_create_engine(x)\nwith e.connect() as c:\n    c.execute(q)",
            Resolved("execute", "session_sync"),
            None,
        ),
        (
            "x",
            "e = sa_create_engine(x)\nwith Session(e) as s:\n    s.query(q)",
            Resolved("query", "session_sync"),
            None,
        ),
        ("x", "e = sa_create_engine(x)\ne = create_engine(x)\ne.dispose()", Unresolved("dispose"), None),
    ],
)
def test_sessions(
    tmp_path: Path, signature: str, body: str, expected: Resolved | Unresolved, owner: str | None
) -> None:
    """A method of a session, engine or connection is awaited only when the object is async after the conversion."""
    lines = "".join(f"    {line}\n" for line in body.splitlines())
    source = f"{SESSION_HEADER}{STORE}def f({signature}):\n{lines}"
    s = project(tmp_path, {"src/app/m.py": source, "src/app/other.py": OTHER})
    found = resolve_in(s, "app.m.f.<locals>.inner" if "def inner" in body else "app.m.f")
    assert found == expected
    assert getattr(found, "owner", None) == owner


RETURNED = (
    "from collections.abc import Iterator\nfrom contextlib import contextmanager\nimport sqlalchemy\n"
    "from sqlalchemy.orm import Session, sessionmaker\nfrom sqlalchemy.ext.asyncio import AsyncSession\n"
    "from kwik.crud import UserCtx\nfrom kwik.database import create_session\nfrom vendor import made\n"
    "engine = sqlalchemy.create_engine('x')\nLocal = sessionmaker(made)\n"
    "def outside() -> Session:\n    return made()\n"
    "def passed(s: Session) -> Session:\n    return s\n"
    "def passed_async(s) -> AsyncSession:\n    return s\n"
    "def sync() -> Session:\n    return Session(engine)\n"
    "def sync_later() -> Session:\n    s = Session(engine)\n    if made:\n        return made()\n    return s\n"
    "def through() -> Session:\n    return sync()\n"
    "def local() -> Session:\n    return Local()\n"
    "def created(e) -> Session:\n    return create_session(e)\n"
    "def wrapped() -> Session:\n    return made(engine)\n"
    "def context() -> UserCtx: ...\n"
    "def recursive(n) -> Session:\n    return recursive(n - 1)\n"
    "@contextmanager\ndef scope(s: Session) -> Iterator[Session]:\n    yield s\n"
    "@contextmanager\ndef sync_scope() -> Iterator[Session]:\n    with Session(engine) as s:\n        yield s\n"
    "class Store:\n    def get(self, i): ...\n"
    "class Repo:\n    def __init__(self, session: Session):\n        self._session = session\n"
    "    @property\n    def session(self) -> Session:\n        return self._session\n"
    "    def current(self) -> Session:\n        return self._session\n"
    "    @property\n    def sync(self) -> Session:\n        return Session(engine)\n"
    "    @property\n    def maker(self) -> sessionmaker: ...\n"
    "    @property\n    def store(self) -> Store: ...\n"
    "def repo(s: Session) -> Repo:\n    return Repo(s)\n"
    "def kept(e) -> Session:\n    r = Repo(create_session(e))\n    return r.session\n"
    "class Keeper:\n    def __init__(self, e):\n        self.session = passed(create_session(e))\n"
    "def sync_repo() -> Repo:\n    return Repo(Session(engine))\n"
)


@pytest.mark.parametrize(
    ("body", "expected"),
    [
        ("outside().flush()", AWAITABLE),
        ("passed(s).flush()", AWAITABLE),
        ("x = passed(s)\nx.flush()", AWAITABLE),
        ("context().session.flush()", AWAITABLE),
        ("with scope(s) as x:\n    x.flush()", AWAITABLE),
        ("Repo(s).session.flush()", AWAITABLE),
        ("repo(s).current().flush()", AWAITABLE),
        ("r.session.flush()", AWAITABLE),
        ("r.maker().flush()", AWAITABLE),
        ("r.store.get(1)", Resolved("app.m.Store.get", "project")),
        ("sync().flush()", STAYS_SYNC),
        ("through().flush()", STAYS_SYNC),
        ("r.sync.flush()", STAYS_SYNC),
        ("with sync_scope() as x:\n    x.flush()", STAYS_SYNC),
        ("local().flush()", STAYS_SYNC),
        ("Repo(Session(q)).session.flush()", STAYS_SYNC),
        ("x = Session(q)\npassed(x).flush()", STAYS_SYNC),
        ("created(q).flush()", AWAITABLE),
        ("kept(q).flush()", AWAITABLE),
        ("Repo(created(q)).session.flush()", AWAITABLE),
        # A sync object may be involved.
        ("sync_later().flush()", Unresolved("flush")),
        ("wrapped().flush()", Unresolved("flush")),
        ("Repo(create_session(q)).session.flush()", AWAITABLE),
        ("Keeper(q).session.flush()", AWAITABLE),
        ("passed(sync()).flush()", STAYS_SYNC),
        ("passed_async(sync()).flush()", STAYS_SYNC),
        ("with scope(sync()) as x:\n    x.flush()", STAYS_SYNC),
        ("Repo(sync()).session.flush()", STAYS_SYNC),
        ("Repo(sync()).current().flush()", STAYS_SYNC),
        ("sync_repo().session.flush()", STAYS_SYNC),
        ("recursive(1).flush()", Unresolved("flush")),
    ],
)
def test_sessions_from_annotated_functions(tmp_path: Path, body: str, expected: Resolved | Unresolved) -> None:
    """A return annotation is trusted like that of a parameter, unless what the function returns says otherwise."""
    lines = "".join(f"    {line}\n" for line in body.splitlines())
    s = project(tmp_path, {"src/app/m.py": f"{RETURNED}def f(s: Session, r: Repo, q):\n{lines}"})
    assert resolve_in(s, "app.m.f") == expected


def test_a_session_with_many_paths_to_its_origin(tmp_path: Path) -> None:
    """Each step to the origin of a session is followed once."""
    steps = "".join(f"    s{number + 1} = s{number} or (s{number} if q else s{number})\n" for number in range(CHAIN))
    functions = "".join(
        f"def g{number + 1}(s: Session) -> Session:\n    return g{number}(s) or g{number}(g{number}(s))\n"
        for number in range(CHAIN)
    )
    source = (
        "from sqlalchemy.orm import Session\ndef g0(s: Session) -> Session:\n    return s\n"
        f"{functions}def f(s0: Session, q):\n{steps}    s{CHAIN}.flush()\n"
    )
    start = time.process_time()
    s = project(tmp_path, {"src/app/m.py": source})
    assert resolve_in(s, "app.m.f") == Resolved("flush", "session_awaitable")
    assert resolve_in(s, "app.m.f", f"g{CHAIN}(s0).flush()") == Resolved("flush", "session_awaitable")
    assert time.process_time() - start < CHAIN_SECONDS


@pytest.mark.parametrize(
    ("functions", "call", "count"),
    [
        (
            [
                f"def g{n}(a: Session, b: Session) -> Session:\n    return g{n + 1}(b, create_session({n})) or a\n"
                for n in range(CHAIN)
            ]
            + [f"def g{CHAIN}(a: Session, b: Session) -> Session:\n    return a or b\n"],
            "g0(s, s).flush()",
            CHAIN,
        ),
        (
            [
                f"def g{n}(h: H) -> H:\n    return g{(n + 1) % RING}(H(h.s, h)) or H(create_session({n}), h.h)\n"
                for n in range(RING)
            ],
            "g0(H(s, None)).s.flush()",
            RING,
        ),
        (
            ["def g(h: H) -> H:\n"]
            + [f"    h = H(h.s, H(create_session({n}), h))\n" for n in range(CHAIN)]
            + ["    return h\n"],
            "g(H(s, None)).h.s.flush()",
            CHAIN,
        ),
    ],
)
def test_functions_called_with_many_kinds_of_objects(
    tmp_path: Path, functions: list[str], call: str, count: int
) -> None:
    """A function is read once for each kind of argument, not for each set of factories behind them."""
    source = (
        "from sqlalchemy.orm import Session\nfrom kwik.database import create_session\n"
        "class H:\n    def __init__(self, s: Session, h: 'H | None'):\n        self.s = s\n        self.h = h\n"
        f"{''.join(functions)}def f(s: Session): ...\n"
    )
    start = time.process_time()
    s = project(tmp_path, {"src/app/m.py": source})
    found = resolve_in(s, "app.m.f", call)
    assert time.process_time() - start < CHAIN_SECONDS
    assert found == Resolved("flush", "session_awaitable")
    assert len(found.conditions) == count


def test_super_in_a_session_class(tmp_path: Path) -> None:
    """``super()`` reaches the methods of SQLAlchemy's class through kwik's."""
    s = project(tmp_path, {"src/app/m.py": SESSION_HEADER + STORE, "src/app/other.py": OTHER})
    assert resolve_in(s, "app.m.Own.m") == Resolved("commit", "session_awaitable")
    assert resolve_in(s, "app.m.Own.m", "super().flush()") == Resolved("flush", "session_awaitable")
    assert resolve_in(s, "app.m.Own.m", "super().__init__()") == Unresolved("__init__")
    assert resolve_in(s, "app.m.Own.m", "self.commit()") == Resolved("commit", "session_awaitable")


@pytest.mark.parametrize("annotation", ["", ": Session", ": AsyncSession"])
@pytest.mark.parametrize(
    "body",
    [
        "{0}.execute(q)",
        "s = {0}\ns.execute(q)",
        "with {0} as s:\n    s.execute(q)",
        "with session_scope(session={0}) as s:\n    s.execute(q)",
        "c = {0}.connection()\nc.execute(q)",
        "def inner():\n    {0}.execute(q)",
        "Holder({0}).session.execute(q)",
        "Holder(session={0}).session.execute(q)",
        "h = Holder({0})\nh.session.execute(q)",
        "h = Holder({0})\ns = h.session\nwith s:\n    s.execute(q)",
        "h = Outer(Holder({0}))\nh.holder.session.execute(q)",
        "ctx = Context(user=None, session={0})\nctx.session.execute(q)",
        "s = create_session(Holder({0}).session.bind)\nHolder({0}).session.connection().execute(q)",
    ],
)
def test_the_sync_session_fixture_is_never_awaited(tmp_path: Path, body: str, annotation: str) -> None:
    """The fixture decides, not the annotation; the ``session`` fixture is the async one."""
    header = (
        "from sqlalchemy.orm import Session\nfrom sqlalchemy.ext.asyncio import AsyncSession\n"
        "from kwik.crud import Context\nfrom kwik.database import create_session, session_scope\n"
        "class Holder:\n    def __init__(self, session: Session):\n        self.session = session\n"
        "class Outer:\n    def __init__(self, holder: Holder):\n        self.holder = holder\n"
    )
    lines = {
        name: "".join(f"    {line}\n" for line in body.format(name).splitlines())
        for name in ("sync_session", "session")
    }
    tests = "".join(f"def test_{name}({name}{annotation}):\n{text}" for name, text in lines.items())
    s = project(tmp_path, {"src/app/__init__.py": "", "tests/test_m.py": header + tests})
    inner = ".<locals>.inner" if "def inner" in body else ""
    found = resolve_in(s, f"tests.test_m.test_sync_session{inner}")
    assert not isinstance(found, Resolved) or (found.kind, found.owner) == ("session_sync", None)
    if body == "{0}.execute(q)":
        assert found == Resolved("execute", "session_sync")
    awaited = ".connection()" in body and annotation != ": Session"  # what an async session gives must be awaited
    if "def inner" not in body and not awaited:
        assert resolve_in(s, "tests.test_m.test_session") == Resolved("execute", "session_awaitable")


@pytest.mark.parametrize(
    ("fixture", "expected"),
    [
        ("def my(sync_session) -> Session:\n    return sync_session\n", Resolved("execute", "session_sync")),
        ("def my(sync_session) -> Session:\n    s = sync_session\n    yield s\n", Resolved("execute", "session_sync")),
        (
            "def my(sync_engine):\n    with Session(sync_engine) as s:\n        yield s\n",
            Resolved("execute", "session_sync"),
        ),
        ("def my(other):\n    yield other\n@pytest.fixture\ndef other(sync_session): return sync_session\n", None),
        ("def my(session):\n    return session\n", Resolved("execute", "session_awaitable")),
        ("def my(vendor):\n    return vendor.make()\n", Unresolved("execute")),
        ("def my(sync_session):\n    return Holder(sync_session).session\n", Resolved("execute", "session_sync")),
        ("def my(engine):\n    return create_session(engine)\n", Resolved("execute", "session_awaitable")),
        ("def my(sync_session, session):\n    return session if vendor else sync_session\n", Unresolved("execute")),
    ],
)
def test_the_session_of_a_project_fixture(tmp_path: Path, fixture: str, expected: Resolved | Unresolved | None) -> None:
    """A fixture of the project gives what it returns or yields; the annotation of the test does not prove it async."""
    header = (
        "import pytest\nfrom kwik.database import create_session\nfrom sqlalchemy.orm import Session\n"
        "class Holder:\n    def __init__(self, session: Session):\n        self.session = session\n"
    )
    test = "def test_x(my: Session):\n    my.execute(q)\n"
    s = project(tmp_path, {"src/app/__init__.py": "", "tests/test_m.py": f"{header}@pytest.fixture\n{fixture}{test}"})
    found = resolve_in(s, "tests.test_m.test_x")
    if expected is None:  # what an untyped parameter holds is not followed, and nothing else proves it async
        assert isinstance(found, Unresolved) or found.owner is None
    else:
        assert found == expected


@pytest.mark.parametrize(
    ("body", "expected"),
    [
        ("sync_engine.dispose()", Resolved("dispose", "session_sync")),
        ("with sync_engine.connect() as c:\n    c.execute(q)", Resolved("execute", "session_sync")),
        ("s = create_session(sync_engine)\ns.execute(q)", Resolved("execute", "session_sync")),
        ("with Session(bind=sync_engine) as s:\n    s.execute(q)", Resolved("execute", "session_sync")),
        ("with rolled_back_session(sync_engine) as s:\n    s.execute(q)", Resolved("execute", "session_sync")),
        ("with rolled_back_session(engine) as s:\n    s.execute(q)", Resolved("execute", "session_awaitable")),
        ("engine.dispose()", Resolved("dispose", "session_awaitable")),
        ("admin_context.session.execute(q)", Resolved("execute", "session_awaitable")),
    ],
)
def test_the_fixtures_of_kwik(tmp_path: Path, body: str, expected: Resolved) -> None:
    """What comes from the ``sync_engine`` fixture is sync too; the other fixtures have their type in 2.0."""
    lines = "".join(f"    {line}\n" for line in body.splitlines())
    source = (
        "from sqlalchemy.orm import Session\nfrom kwik.database import create_session\n"
        "from kwik.testing.fixtures import rolled_back_session\n"
        f"def test_x(sync_engine, engine, admin_context):\n{lines}"
    )
    s = project(tmp_path, {"src/app/__init__.py": "", "tests/test_m.py": source})
    assert resolve_in(s, "tests.test_m.test_x") == expected


TARGETS = (
    "import abc\nimport functools\nimport typing\nfrom contextlib import contextmanager\n"
    "from fastapi import APIRouter, Depends\nfrom typing import overload\n"
    "from kwik.crud import AutoCRUD, crud_users\nfrom kwik.auth import AuthSession, InMemoryAuthSessionStore\n"
    "from kwik.dependencies import AuthSessions, current_user\nfrom vendor import client, make, retry\n"
    "from app.auth import Store\nfrom app import auth as other\n"
    "router = APIRouter()\nstore = Store()\nalias = store.get\n"
    "def plain(): ...\n"
    "@retry\ndef retried(): ...\n"
    "@functools.lru_cache\ndef cached(): ...\n"
    "@contextmanager\ndef scope():\n    yield\n"
    "@router.get('/')\ndef route(): ...\n"
    "def wrapped():\n    @functools.wraps(plain)\n    def inner(): ...\n    inner()\n"
    "@overload\ndef over(a: int): ...\n@overload\ndef over(a: str): ...\ndef over(a): ...\n"
    "if make():\n    def twice(): ...\n    async def mixed(): ...\n    async def both(): ...\n"
    "    async def streams():\n        yield\n    class either: ...\n"
    "else:\n    def twice():\n        plain()\n    def mixed(): ...\n    async def both(): ...\n"
    "    async def streams():\n        yield\n    async def either(): ...\n"
    "class Proto(typing.Protocol):\n    def fetch(self): ...\n"
    "class Generic(typing.Protocol[int]):\n    def fetch(self): ...\n"
    "class Impl(Proto):\n    def fetch(self): ...\n"
    "class Base(abc.ABC):\n"
    "    @abc.abstractmethod\n    def load(self): ...\n"
    "    @property\n    def prop(self): ...\n"
    "    @retry\n    def tried(self): ...\n"
    "    def run(self): ...\n"
    "class Child(Base):\n"
    "    def __init__(self, given):\n        self.given = given\n        self.run = given\n"
    "    def m(self):\n        plain()\n"
    "    @staticmethod\n    def s():\n        plain()\n"
    "class Bare: ...\n"
    "class Books(AutoCRUD): ...\n"
    "class Unsure(make(), Base):\n    def m(self):\n        plain()\n"
    "class Late(Base, make()):\n    def m(self):\n        plain()\n"
    "class Callable:\n    def __call__(self): ...\n"
    "callable_ = Callable()\n"
    "def f(plain_, sessions: AuthSessions, memory: InMemoryAuthSessionStore, c: Child, ctx,\n"
    "      proto: Proto, generic: Generic, impl: Impl):\n"
    "    def nested(): ...\n    nested()\n"
    "def shadowed(plain, store):\n    plain()\n"
)


@pytest.mark.parametrize(
    ("call", "expected"),
    [
        ("plain()", Resolved("app.m.plain", "project")),
        ("nested()", Resolved("app.m.f.<locals>.nested", "project")),
        ("other.Store.make()", Resolved("app.auth.Store.make", "project")),
        ("store.get(1)", Resolved("app.auth.Store.get", "project")),
        ("alias(1)", Resolved("app.auth.Store.get", "project")),
        ("Store.get(store, 1)", Resolved("app.auth.Store.get", "project")),
        # Static and class methods, through the class and through an instance.
        ("Store.make()", Resolved("app.auth.Store.make", "project")),
        ("store.make()", Resolved("app.auth.Store.make", "project")),
        ("Store.load()", Resolved("app.auth.Store.load", "project")),
        ("store.load()", Resolved("app.auth.Store.load", "project")),
        # A constructor runs ``__init__``, when the project defines it.
        ("Store()", Resolved("app.auth.Store.__init__", "project")),
        ("Store().get(1)", Resolved("app.auth.Store.get", "project")),
        ("Bare()", Unresolved("Bare")),
        ("Books()", Unresolved("Books")),
        ("AutoCRUD()", Resolved(AUTOCRUD, "kwik")),
        ("AutoCRUD[1, 2]()", Resolved(AUTOCRUD, "kwik")),
        ("Store[int]()", Resolved("app.auth.Store.__init__", "project")),
        ("AuthSession()", Resolved("kwik.auth.store.AuthSession", "kwik")),
        ("APIRouter()", Unresolved("APIRouter")),
        # Decorators that give back the function or call it as it is, and the others.
        ("route()", Resolved("app.m.route", "project")),
        ("c.load()", Resolved("app.m.Base.load", "project")),
        ("retried()", Unresolved("retried")),
        ("cached()", Unresolved("cached")),
        ("scope()", Unresolved("scope")),
        ("c.tried()", Unresolved("tried")),
        ("c.prop()", Unresolved("prop")),
        ("c.prop.get()", Unresolved("get")),
        # Several definitions of a name.
        ("over(1)", Resolved("app.m.over", "project")),
        ("twice()", Unresolved("twice")),
        ("mixed()", Unresolved("mixed")),
        ("both()", Resolved("app.m.both", "project")),
        ("streams()", Unresolved("streams")),
        ("either()", Unresolved("either")),
        # The stub of a protocol is not what runs; an abstract method or an ordinary base converts with its overrides.
        ("proto.fetch()", Unresolved("fetch")),
        ("generic.fetch()", Unresolved("fetch")),
        ("impl.fetch()", Resolved("app.m.Impl.fetch", "project")),
        # Names of kwik.
        ("crud_users.get_by_email(email=1, context=ctx)", Resolved("kwik.crud.users._CRUDUsers.get_by_email", "kwik")),
        ("AutoCRUD.get(crud_users)", Resolved(f"{AUTOCRUD}.get", "kwik")),
        ("sessions.revoke(1)", Resolved("kwik.auth.store.AuthSessionStore.revoke", "kwik")),
        ("memory.revoke(1)", Resolved("kwik.auth.memory.InMemoryAuthSessionStore.revoke", "kwik")),
        ("crud_users.unlisted()", Unresolved("unlisted")),
        ("current_user()", Unresolved("current_user")),
        # Names that are no definition: the fallback of ``resolve`` is not a target.
        ("client.get(1)", Unresolved("get")),
        ("router.get('/')", Unresolved("get")),
        ("c.missing()", Unresolved("missing")),
        ("c.run()", Unresolved("run")),
        ("c.given()", Unresolved("given")),
        ("callable_()", Unresolved("callable_")),
        ("plain_()", Unresolved("plain_")),
        ("print()", Unresolved("print")),
        ("super().get()", Unresolved("get")),
        ("make()()", Unresolved(None)),
        ("ctx['key']()", Unresolved(None)),
        ("(lambda plain: plain())(1)", Unresolved(None)),
    ],
)
def test_targets(tmp_path: Path, call: str, expected: Resolved | Unresolved) -> None:
    """A target is a definition of the project or a row of the table; anything else is not claimed."""
    s = project(tmp_path, {"src/app/m.py": TARGETS, "src/app/auth.py": STORE})
    assert resolve_in(s, "app.m.f", call) == expected


@pytest.mark.parametrize(
    "source",
    [
        "def load() -> A: ...\nload = made.task(load)\n",
        "def load() -> A: ...\nload = retry(load)\n",
        "if made:\n    def load() -> A: ...\nelse:\n    load = made()\n",
        "def load() -> A: ...\nfor load in made: ...\n",
        "def load() -> A: ...\ndef change():\n    global load\n    load = made()\n",
        "class load(A): ...\nload = retry(load)\n",
        "class load(A):\n    def __init__(self): ...\nload = retry(load)\n",
        "if made:\n    class load(A): ...\nelse:\n    load = made()\n",
    ],
)
def test_a_name_rebound_by_a_call_is_not_its_definition(tmp_path: Path, source: str) -> None:
    """What a call returned may not be the function or class it was given, here or where it is imported."""
    head = "from vendor import made, retry\nclass A:\n    @staticmethod\n    def go(): ...\n"
    s = project(
        tmp_path,
        {
            "src/app/m.py": f"{head}{source}def f(): ...\n",
            "src/app/n.py": "from app.m import load\nfrom app import m\ndef f(): ...\n",
        },
    )
    for call, name in (("load()", "load"), ("load().go()", "go"), ("load.go()", "go")):
        assert resolve_in(s, "app.m.f", call) == Unresolved(name), call
        assert resolve_in(s, "app.n.f", call) == Unresolved(name), call
    assert resolve_in(s, "app.n.f", "m.load()") == Unresolved("load")
    assert resolve_in(s, "app.m.f", "A.go()") == Resolved("app.m.A.go", "project")


def test_a_method_rebound_by_a_call_is_not_its_definition(tmp_path: Path) -> None:
    """The same holds in the body of a class."""
    source = (
        "from vendor import retry\nclass A:\n    def go(self) -> 'A': ...\n    go = retry(go)\n    def run(self): ...\n"
        "def f(a: A): ...\n"
    )
    s = project(tmp_path, {"src/app/m.py": source})
    assert resolve_in(s, "app.m.f", "a.go()") == Unresolved("go")
    assert resolve_in(s, "app.m.f", "a.go().run()") == Unresolved("run")
    assert resolve_in(s, "app.m.f", "a.run()") == Resolved("app.m.A.run", "project")


FLOWS = (
    "from collections.abc import AsyncIterator\nfrom contextlib import asynccontextmanager\n"
    "from dataclasses import dataclass, field\nfrom fastapi import Depends\nimport sqlalchemy as sa\n"
    "from sqlalchemy.orm import Session\nfrom sqlalchemy.ext.asyncio import AsyncSession\n"
    "from kwik.database import create_session, async_session_scope\n"
    "from kwik.testing.fixtures import rolled_back_session\nfrom vendor import made, call\n"
    "eng = sa.create_engine('x')\nsync = Session(eng)\n"
    "class Holder:\n    def __init__(self, session: Session):\n        self.session = session\n"
    "class Unit:\n    def __init__(self, sessions):\n        self.session: Session = sessions[0]\n"
    "class Default:\n    def __init__(self, x=1, session: Session = Session(eng)):\n        self.session = session\n"
    "    def m(self):\n        self.session.flush()\n"
    "class Later:\n    def open(self, s: Session = Session(eng)):\n        self.session = s\n"
    "@dataclass\nclass Data:\n    session: Session = field(default_factory=lambda: Session(eng))\n"
    "def sync_db():\n    yield Session(eng)\n"
    "def passed(s: Session = Session(eng)) -> Session:\n    return s\n"
    "async def aget(s: Session) -> Session:\n    return s\n"
    "@asynccontextmanager\nasync def ascope(s: Session) -> AsyncIterator[Session]:\n    yield s\n"
    "@asynccontextmanager\nasync def sync_scope() -> AsyncIterator[Session]:\n"
    "    with Session(eng) as c:\n        yield c\n"
    "@asynccontextmanager\nasync def sync_connection() -> AsyncIterator[sa.Connection]:\n"
    "    with eng.connect() as c:\n        yield c\n"
    "class Db:\n    engine = sa.create_engine('x')\n    shared: Session = sync\n"
    "    @classmethod\n    def c(cls):\n        with create_session(cls.engine) as s:\n            s.flush()\n"
    "    def i(self):\n        with create_session(type(self).engine) as s:\n            s.flush()\n"
    "    def d(self):\n        with create_session(self.__class__.engine) as s:\n            s.flush()\n"
    "class TestDb(Db):\n    def u(self):\n        with create_session(super().engine) as s:\n            s.flush()\n"
)


@pytest.mark.parametrize(
    "body",
    [
        "Holder(*[sync]).session.flush()",
        "Holder(**{'session': sync}).session.flush()",
        "p = (sync, 1)\nHolder(p[0]).session.flush()",
        "p = {'s': sync}\nHolder(p['s']).session.flush()",
        "p = [sync]\nHolder(p[-1]).session.flush()",
        "a, b = sync, 1\nHolder(a).session.flush()",
        "(a, *b), c = (sync, 1), 2\nHolder(b).session.flush()",
        "for a in [sync]:\n    Holder(a).session.flush()",
        "for a, b in made([sync]):\n    Holder(a).session.flush()",
        "[Holder(a).session.flush() for a in [sync]]",
        "[Holder(a).session.flush() for a, _ in zip([sync], q)]",
        "with made(sync) as (a, b):\n    Holder(a).session.flush()",
        "async with made(sync) as a:\n    Holder(a).session.flush()",
        "match (sync, 1):\n    case (a, _):\n        Holder(a).session.flush()",
        "match made(sync):\n    case {'s': a, **rest}:\n        Holder(rest).session.flush()",
        "match [sync]:\n    case [*a]:\n        Holder(a).session.flush()",
        "a = []\na += [sync]\nHolder(a).session.flush()",
        "Holder((a := sync)).session.flush()",
        "Holder([sync][0] if q else s).session.flush()",
        "Holder((lambda: sync)()).session.flush()",
        "Holder(made(lambda: sync)).session.flush()",
        "Holder([x for x in [sync]][0]).session.flush()",
        "Holder(f'{sync}').session.flush()",
        "Holder((await call(sync))).session.flush()",
        "Holder(call(key=[sync])).session.flush()",
        "Holder(not sync).session.flush()",
        "Holder([sync] + q).session.flush()",
        "Unit([sync]).session.flush()",
        "Default().session.flush()",
        "Default(1).session.flush()",
        "Default(*q).session.flush()",
        "Default(**q).session.flush()",
        "h = Default()\nh.session.flush()",
        "h.session.flush()",
        "Later().session.flush()",
        "Data().session.flush()",
        "passed().flush()",
        "unpassed.flush()",
        "depends.flush()",
        "x = await aget(sync)\nx.flush()",
        "async with ascope(sync) as x:\n    x.flush()",
        "async with ascope(*[sync]) as x:\n    x.flush()",
        "async with sync_scope() as x:\n    x.flush()",
        "async with sync_connection() as x:\n    x.commit()",
        "async with async_session_scope(session=sync) as x:\n    x.flush()",
        "with create_session(Db.engine) as x:\n    x.flush()",
        "with create_session(TestDb.engine) as x:\n    x.flush()",
        "with create_session(type(t).engine) as x:\n    x.flush()",
        "TestDb.engine.dispose()",
        "TestDb.shared.flush()",
    ],
)
def test_a_sync_object_is_followed_through_any_expression(tmp_path: Path, body: str) -> None:
    """An expression the walk knows nothing of carries what its parts carry."""
    lines = "".join(f"    {line}\n" for line in body.splitlines())
    signature = "s: Session, q, h: Default, t: TestDb, unpassed: Session = sync, depends: Session = Depends(sync_db)"
    s = project(tmp_path, {"src/app/m.py": f"{FLOWS}async def f({signature}):\n{lines}"})
    found = resolve_in(s, "app.m.f")
    assert not isinstance(found, Resolved) or (found.kind, found.owner) == ("session_sync", None)


@pytest.mark.parametrize("function", ["Db.c", "Db.i", "Db.d", "TestDb.u", "Default.m"])
def test_a_sync_class_variable_is_followed_from_a_method(tmp_path: Path, function: str) -> None:
    """A class is read through ``cls``, ``type(self)``, ``self.__class__`` and ``super()`` too."""
    s = project(tmp_path, {"src/app/m.py": FLOWS})
    found = resolve_in(s, f"app.m.{function}")
    assert not isinstance(found, Resolved) or (found.kind, found.owner) == ("session_sync", None)


@pytest.mark.parametrize(
    ("body", "factories"),
    [
        ("Holder(*[s]).session.flush()", []),
        ("Holder(**{'session': s}).session.flush()", []),
        ("a, b = s, 1\nHolder(a).session.flush()", []),
        ("Unit([s]).session.flush()", []),
        ("Default(1, s).session.flush()", []),
        ("Default(session=s).session.flush()", []),
        ("passed(s).flush()", []),
        ("(await aget(s)).flush()", []),
        ("async with ascope(s) as x:\n    x.flush()", []),
        ("depends.flush()", []),
        ("optional.flush()", []),
        ("x = await aget(create_session(e))\nx.flush()", ["create_session(e)"]),
        ("Holder(*[create_session(e)]).session.flush()", ["create_session(e)"]),
        ("a, b = create_session(e), 1\nHolder(a).session.flush()", ["create_session(e)"]),
        ("Holder([a for a in [create_session(e)]][0]).session.flush()", ["create_session(e)"]),
        ("async with ascope(create_session(e)) as x:\n    x.flush()", ["create_session(e)"]),
        ("async with async_session_scope(session=create_session(e)) as x:\n    x.flush()", ["create_session(e)"]),
        ("async with rolled_back_session(e) as x:\n    x.flush()", []),
    ],
)
def test_an_async_session_is_followed_through_any_expression(tmp_path: Path, body: str, factories: list[str]) -> None:
    """The same forms keep an async session proven, and name the factories it needs."""
    lines = "".join(f"    {line}\n" for line in body.splitlines())
    signature = "s: Session, e, depends: Session = Depends(made), optional: Session | None = None"
    s = project(tmp_path, {"src/app/m.py": f"{FLOWS}async def f({signature}):\n{lines}"})
    found = resolve_in(s, "app.m.f")
    assert found == AWAITABLE
    assert [libcst.Module([]).code_for_node(condition.call) for condition in found.conditions] == factories


def test_scopes_and_hierarchies(tmp_path: Path) -> None:
    """The function decides what a name means, and only bases certain to come first are followed."""
    s = project(tmp_path, {"src/app/m.py": TARGETS, "src/app/auth.py": STORE})
    load = Resolved("app.m.Base.load", "project")
    assert resolve_in(s, "app.m.shadowed") == Unresolved("plain")
    assert resolve_in(s, "app.m.shadowed", "store.get(1)") == Unresolved("get")
    assert resolve_in(s, "app.m.wrapped") == Resolved("app.m.wrapped.<locals>.inner", "project")
    for call in ("super().load()", "super(Child, self).load()", "self.load()"):
        assert resolve_in(s, "app.m.Child.m", call) == load, call
    for call in ("super(Base, self).load()", "super(Child, other).load()", "super().missing()"):
        assert isinstance(resolve_in(s, "app.m.Child.m", call), Unresolved), call
    assert resolve_in(s, "app.m.Child.s", "super().load()") == Unresolved("load")
    assert resolve_in(s, "app.m.Unsure.m", "super().load()") == Unresolved("load")
    assert resolve_in(s, "app.m.Late.m", "self.load()") == load


def test_super_after_a_star_import_and_under_another_meaning(tmp_path: Path) -> None:
    """A star import that may bind any name does not hide ``super``; a definition of the project does."""
    classes = "class A:\n    def m(self): ...\nclass B(A):\n    def m(self):\n        super().m()\n"
    s = project(
        tmp_path,
        {"src/app/m.py": f"from vendor import *\n{classes}", "src/app/n.py": f"def super(): ...\n{classes}"},
    )
    assert resolve_in(s, "app.m.B.m") == Resolved("app.m.A.m", "project")
    assert resolve_in(s, "app.n.B.m") == Unresolved("m")


def test_calls_outside_functions(tmp_path: Path) -> None:
    """A call of a module or class body is resolved in that scope."""
    source = "def load(): ...\nclass A:\n    def load(): ...\n    x = load()\nx = load()\n"
    s = project(tmp_path, {"src/app/m.py": source})
    cls = s.classes["app.m.A"]
    module = s.index.modules["app.m"].wrapper.module
    in_class = resolve_call(last_call(cls.node), module="app.m", function=cls, symbols=s, manifest=s.manifest)
    in_module = resolve_call(last_call(module), module="app.m", function=None, symbols=s, manifest=s.manifest)
    assert in_class == Resolved("app.m.A.load", "project")
    assert in_module == Resolved("app.m.load", "project")


def test_project_definitions_win_over_the_table(tmp_path: Path) -> None:
    """When kwik itself is converted, its functions and methods are targets of the project."""
    s = project(
        tmp_path,
        {
            "src/kwik/crud/autocrud.py": "class AutoCRUD:\n    def get(self): ...\n",
            "src/kwik/database.py": "from vendor import make\ncreate_session = make()\n",
            "src/kwik/m.py": (
                "from kwik.crud.autocrud import AutoCRUD\nfrom kwik.database import create_session\n"
                "def f(crud: AutoCRUD):\n    crud.get()\n"
            ),
        },
    )
    assert resolve_in(s, "kwik.m.f") == Resolved("kwik.crud.autocrud.AutoCRUD.get", "project")
    assert resolve_in(s, "kwik.m.f", "crud.create()") == Unresolved("create")
    assert resolve_in(s, "kwik.m.f", "create_session(1)") == Unresolved("create_session")


def test_overlay_rows_are_targets(tmp_path: Path) -> None:
    """A library function listed in an overlay is resolved like one of kwik, under its canonical name."""
    write(tmp_path / "extra.toml", symbol_row("lib.core.fetch", aliases=["lib.fetch"]))
    s = project(
        tmp_path,
        {
            "pyproject.toml": '[tool.kwik-migrate]\nmanifest_overlays = ["extra.toml"]\n',
            "src/app/m.py": "import lib\ndef f():\n    lib.fetch()\n",
        },
    )
    assert resolve_in(s, "app.m.f") == Resolved("lib.core.fetch", "kwik")


def test_the_methods_of_a_protocol_are_coroutines() -> None:
    """A resolved method of a protocol of kwik is one the table makes a coroutine."""
    m = Manifest.load()
    assert m.is_coroutine("kwik.auth.store.AuthSessionStore.revoke")
    assert not m.is_coroutine("kwik.auth.store.AuthSessionStore.close")


@pytest.mark.parametrize(
    ("signature", "body", "expected"),
    [
        ("e", "s = create_session(e)\ns.flush()", ["create_session(e)"]),
        ("x", "e = create_engine(x)\ns = create_session(e)\ns.flush()", ["create_engine(x)", "create_session(e)"]),
        ("s: Session", "with session_scope(session=s) as t:\n    t.flush()", ["session_scope(session=s)"]),
        ("x", "with create_engine(x).begin() as c:\n    c.execute(q)", ["create_engine(x)"]),
        ("s: Session, e", "s = s or create_session(e)\ns.flush()", ["create_session(e)"]),
        ("e", "with rolled_back_session(e) as s:\n    s.flush()", ["rolled_back_session(e)"]),
        ("e", "s = create_session(e)\ns.begin()", ["create_session(e)"]),
        ("e", "async with rolled_back_session(e) as s:\n    s.flush()", []),
        ("e", "s = create_async_session(e)\ns.flush()", []),
        ("e", "Repo(create_session(e), 1, 2).session.flush()", ["create_session(e)"]),
        ("s: Session", "s.flush()", []),
        ("ctx", "ctx.session.flush()", []),
        ("app", "with app.state.SessionLocal() as s:\n    s.flush()", ["app.state.SessionLocal()"]),
        ("app", "async with app.state.SessionLocal() as s:\n    s.flush()", []),
        ("", "shared.flush()", ["create_session(make())"]),
        ("r: Repo", "r.opened.flush()", ["create_session(engine)"]),
        (
            "e",
            "with create_session_factory(e)() as s:\n    s.flush()",
            ["create_session_factory(e)", "create_session_factory(e)()"],
        ),
        ("f: sessionmaker", "f().flush()", ["f()"]),
    ],
)
def test_the_conditions_of_a_session(tmp_path: Path, signature: str, body: str, expected: list[str]) -> None:
    """A resolved call names the factory calls its receiver comes from, wherever they are."""
    lines = "".join(f"    {line}\n" for line in body.splitlines())
    header = "from kwik.testing.fixtures import rolled_back_session\n"
    source = f"{SESSION_HEADER}{header}def f({signature}):\n{lines}"
    s = project(tmp_path, {"src/app/m.py": source, "src/app/other.py": OTHER})
    found = resolve_in(s, "app.m.f")
    assert isinstance(found, Resolved)
    assert found.owner is not None
    assert [libcst.Module([]).code_for_node(condition.call) for condition in found.conditions] == expected


@pytest.mark.parametrize(
    ("call", "expected"),
    [
        ("s.run_sync(work)", "app.m.work"),
        ("s.run_sync(work, 1)", "app.m.work"),
        ("s.run_sync(fn=work)", "app.m.work"),
        ("s.run_sync(partial(work, x=1))", "app.m.work"),
        ("s.run_sync(functools.partial(partial(work, 1), 2))", "app.m.work"),
        ("s.run_sync(box.work)", "app.m.Box.work"),
        ("s.run_sync(lambda session: work(session))", "lambda session: work(session)"),
        ("c.run_sync(work)", "app.m.work"),
        ("unknown.run_sync(work)", "app.m.work"),
        # A call of ``run_sync`` whose function is not found.
        ("s.run_sync(unknown)", ""),
        ("s.run_sync()", ""),
        ("s.run_sync(*unknown)", ""),
        ("s.run_sync(unknown(work))", ""),
        ("run_sync(work)", None),
        ("s.execute(work)", None),
        ("to_thread.run_sync(work)", None),
        ("anyio.to_thread.run_sync(work)", None),
    ],
)
def test_the_callbacks_of_run_sync(tmp_path: Path, call: str, expected: str | None) -> None:
    """The function SQLAlchemy calls with a sync session is found, not one run in a thread."""
    source = (
        "import anyio\nimport functools\nfrom functools import partial\nfrom anyio import to_thread\n"
        "from sqlalchemy.ext.asyncio import AsyncConnection, AsyncSession\n"
        "class Box:\n    def work(self, session): ...\n"
        "def work(session, x=None): ...\n"
        "def f(s: AsyncSession, c: AsyncConnection, box: Box, unknown): ...\n"
    )
    s = project(tmp_path, {"src/app/m.py": source})
    node = libcst.ensure_type(libcst.parse_expression(call), libcst.Call)
    found = run_sync_callback(node, module="app.m", function=s.functions["app.m.f"], symbols=s)
    if expected is None:
        assert found is None
    else:
        target = found.callback
        assert (
            libcst.Module([]).code_for_node(target) if isinstance(target, libcst.Lambda) else target or ""
        ) == expected


@pytest.fixture(scope="module")
def session_index() -> SymbolIndex:
    """Return the symbols of the fixture project whose sessions come from dependencies, services and fixtures."""
    return build(FIXTURES / "convert_sessions")


def answers(symbols: SymbolIndex, function: str) -> dict[str, str]:
    """Return the answer for each call of a method in the body of ``function``, with the factories it needs."""
    info = symbols.functions[function]
    found = {}
    for call in calls_in(info.node.body):
        if not isinstance(call.func, libcst.Attribute):
            continue
        target = resolve_call(call, module=info.module, function=info, symbols=symbols, manifest=symbols.manifest)
        answer = "unresolved" if isinstance(target, Unresolved) else target.kind
        needed = [
            f"{c.factory.rpartition('.')[2]} in {(c.function or c.module).removeprefix('app.')}"
            for c in getattr(target, "conditions", ())
        ]
        found[libcst.Module([]).code_for_node(call.func)] = ", ".join([answer, *needed])
    return found


ENGINE_OF_DB = "create_engine in db"
FROM_GET_DB = f"session_awaitable, {ENGINE_OF_DB}, create_session_factory in db, sessionmaker in db.get_db"
FROM_SCOPE = f"session_awaitable, {ENGINE_OF_DB}, session_scope in db.get_scoped_db, create_session in db.get_scoped_db"
FROM_NEW = f"session_awaitable, {ENGINE_OF_DB}, create_session in db.new_session"
FROM_WORK = f"session_awaitable, {ENGINE_OF_DB}, create_session in db.unit_of_work"
FROM_CATALOGUE = f"session_awaitable, {ENGINE_OF_DB}, create_session in services.Catalogue.session"
FROM_REPORT = f"session_awaitable, {ENGINE_OF_DB}, create_session in services.LoanReport.__init__"
FROM_OWN = "session_awaitable, create_session in tests.conftest.created_session"


@pytest.mark.parametrize(
    ("function", "expected"),
    [
        ("app.api.load_user", {"session.get": FROM_GET_DB}),
        ("app.api.list_books", {"session.scalars": FROM_GET_DB, "session.scalars(stmt).all": "unresolved"}),
        ("app.api.list_annotated", {"session.scalars": FROM_GET_DB, "session.scalars(stmt).all": "unresolved"}),
        ("app.api.list_scoped", {"session.scalars": FROM_SCOPE, "session.scalars(stmt).all": "unresolved"}),
        ("app.api.list_archived", {"session.scalars": "session_sync", "session.scalars(stmt).all": "unresolved"}),
        (
            "app.api.list_archived_annotated",
            {"session.scalars": "session_sync", "session.scalars(stmt).all": "unresolved"},
        ),
        ("app.api.get_book", {"repository.find": "project", "repository.session.get": FROM_GET_DB}),
        ("app.api.get_with_context", {"ctx.session.execute": FROM_SCOPE}),
        ("app.api.lend", {"service.lend": "project", "service._session.commit": FROM_GET_DB}),
        ("app.db.get_db", {"db.close": FROM_GET_DB}),
        ("app.db.unit_of_work", {"db.commit": FROM_WORK}),
        ("app.export.write_rows", {"session.execute": "session_awaitable", "session.execute(stmt).all": "unresolved"}),
        ("app.export.export", {"LoanService(session, None).lend": "project"}),
        ("app.api.list_provided", {"session.scalars": "session_sync", "session.scalars(stmt).all": "unresolved"}),
        ("app.api.copy", {"sessions.main.execute": FROM_GET_DB, "sessions.archive.execute": "session_sync"}),
        ("app.jobs.nightly", {"asyncio.run": "unresolved"}),
        (
            "app.jobs.nightly.<locals>._run",
            {
                "scoped.execute": f"session_awaitable, {ENGINE_OF_DB}, create_session in jobs.nightly, "
                "session_scope in jobs.nightly.<locals>._run"
            },
        ),
        ("app.jobs.hourly", {"session.execute": FROM_NEW, "work.execute": FROM_WORK}),
        (
            "app.jobs.once",
            {
                "next(get_db()).execute": FROM_GET_DB,
                "Catalogue().session.execute": FROM_CATALOGUE,
                "ImportJob().run": "project",
                "ArchiveJob().session.execute": "session_sync",
                "ArchiveJob().close": "project",
            },
        ),
        (
            "app.jobs.report",
            {
                "reports.connect": "session_awaitable",
                "connection.execute": "session_awaitable",
                "reports.dispose": "session_awaitable",
            },
        ),
        ("app.services.BookRepository.find", {"self.session.get": FROM_GET_DB}),
        (
            "app.services.LoanService.lend",
            {"self._session.add": "session_sync", "self._session.flush": "session_awaitable"},
        ),
        ("app.services.Catalogue.count", {"self.session.scalar": FROM_CATALOGUE}),
        ("app.services.Archive.count", {"self.session.scalar": "session_sync"}),
        ("app.services.ArchiveJob.run", {"self.session.execute": "session_sync"}),
        ("app.services.ImportJob.run", {"self.session.execute": FROM_NEW}),
        ("app.services.Job.close", {"self.session.close": "unresolved"}),
        ("app.services.Report.rows", {"self.session.execute": FROM_REPORT}),
        ("app.services.Counter.count", {"context.session.scalar": "session_awaitable"}),
        ("tests.conftest.session", {"session.add": "session_sync", "session.flush": "session_awaitable"}),
        ("tests.conftest.created_session", {"db.close": FROM_OWN}),
        ("tests.legacy.conftest.session", {"session.expire_all": "session_sync"}),
        ("tests.archive.test_totals.test_totals", {"session.scalar": "session_sync"}),
        ("tests.legacy.test_archive.TestArchive.test_count", {"self.session.scalar": "session_sync"}),
        ("tests.legacy.test_archive.test_nested_override", {"session.scalar": "session_awaitable"}),
        (
            "tests.test_services.test_lend",
            {"LoanService(session, None).lend": "project", "session.scalar": "session_awaitable"},
        ),
        ("tests.test_services.test_unannotated", {"session.scalar": "session_awaitable"}),
        ("tests.test_services.test_created_session", {"created_session.execute": FROM_OWN}),
        ("tests.test_services.test_export", {"legacy_session.commit": "session_sync"}),
        (
            "tests.test_services.TestLoans.test_refresh",
            {"admin_context.session.execute": "session_awaitable", "self.session.execute": "session_awaitable"},
        ),
    ],
)
def test_the_sessions_of_an_application(session_index: SymbolIndex, function: str, expected: dict[str, str]) -> None:
    """Dependencies, services, attributes, nested functions and fixtures lead to the factory or to a sync source."""
    assert answers(session_index, function) == expected


def test_the_owner_of_a_session_that_stays_sync(session_index: SymbolIndex) -> None:
    """A method the table lists as sync has an owner; one of a sync object has none."""
    assert resolve_in(session_index, "app.services.LoanService.lend", "self._session.add(1)").owner == SESSION
    assert resolve_in(session_index, "app.services.Archive.count", "self.session.add(1)").owner is None


CONDITIONAL = (
    "from typing import Annotated\nfrom fastapi import Depends, Security\nimport sqlalchemy\n"
    "from sqlalchemy.orm import Session, sessionmaker\nfrom kwik.crud import Context\n"
    "from kwik.database import create_engine, create_session, create_session_factory, session_scope\n"
    "from vendor import made, retry\n"
    "eng = sqlalchemy.create_engine('x')\nLocal = create_session_factory(made)\n"
    "def new() -> Session:\n    return create_session(made)\n"
    "def by_with():\n    with create_session(made) as s:\n        yield s\n"
    "def by_from():\n    yield from by_with()\n"
    "def sync_db():\n    with Session(eng) as s:\n        yield s\n"
    "def either():\n    yield create_session(made) if made else Session(eng)\n"
    "def make_ctx() -> Context:\n    return Context(user=None, session=create_session(made))\n"
    "def sync_ctx() -> Context:\n    return Context(user=None, session=Session(eng))\n"
    "SyncDb = Annotated[Session, Depends(sync_db)]\nAlias = SyncDb\nNewDb = Annotated[Session, Depends(new)]\n"
    "class Opens:\n    def __init__(self, session=None):\n        self._session = create_session(made)\n"
    "        self.session = session or create_session(made)\n"
    "class Svc:\n    def __init__(self, session: Session, user):\n        self.session = session\n"
    "        self.user = user\n    def run(self): ...\n"
    "class Base:\n    def __init__(self, session: Session):\n        self.session = session\n"
    "class Job(Base):\n    def __init__(self):\n        super().__init__(Session(made))\n"
    "class NewJob(Base):\n    def __init__(self):\n        Base.__init__(self, session=create_session(made))\n"
    "class Given(Base):\n    def __init__(self, s: Session):\n        super().__init__(s)\n"
    "class Written:\n    session: Session\n    def __init__(self):\n        self.session = Session(made)\n"
    "class Lazy:\n    _s: Session | None = None\n    def open(self):\n        self._s = Session(made)\n"
    "class Unknown:\n    session: Session\n    def __init__(self):\n        self.session = made()\n"
    "def mk() -> Session:\n    return Session(made)\nmk = retry(mk)\n"
    "def mk_new() -> Session:\n    return create_session(made)\nmk_new = retry(mk_new)\n"
    "def load(s: Session):\n    return s.get(made, 1)\n"
    "def user_of(s: Session = Depends(sync_db)):\n    return s.scalar(made)\n"
)
NEW = "session_awaitable, create_session in m"


@pytest.mark.parametrize(
    ("signature", "body", "expected"),
    [
        # Where FastAPI says what fills a parameter, in either place.
        *(
            (signature, "s.flush()", expected)
            for source, expected in (
                ("new", f"{NEW}.new"),
                ("by_with", f"{NEW}.by_with"),
                ("by_from", f"{NEW}.by_with"),
                ("lambda: create_session(1)", f"{NEW}"),
                ("sync_db", "session_sync"),
                ("either", "unresolved"),
                ("made", "session_awaitable"),
            )
            for signature in (
                f"s: Session = Depends({source})",
                f"s: Annotated[Session, Depends({source})]",
                f"s: Annotated[Session, Security({source}, scopes=[])] | None",
                f"s: Annotated[Session, Depends(dependency={source})] = None",
            )
        ),
        ("s: Alias", "s.flush()", "session_sync"),
        ("s: NewDb", "s.flush()", f"{NEW}.new"),
        ("c: Context = Depends(make_ctx)", "c.session.flush()", f"{NEW}.make_ctx"),
        ("c: Context = Depends(sync_ctx)", "c.session.flush()", "session_sync"),
        ("v: Annotated[Svc, Depends()]", "v.session.flush()", "session_awaitable"),
        (
            "f: sessionmaker = Local",
            "f().flush()",
            "session_awaitable, create_session_factory in m, sessionmaker in m.f",
        ),
        # What another function or a constructor makes.
        ("", "new().flush()", f"{NEW}.new"),
        ("", "make_ctx().session.flush()", f"{NEW}.make_ctx"),
        ("", "next(by_with()).flush()", f"{NEW}.by_with"),
        ("", "next(sync_db()).flush()", "session_sync"),
        ("", "Opens()._session.flush()", f"{NEW}.Opens.__init__"),
        ("o: Opens", "o._session.flush()", f"{NEW}.Opens.__init__"),
        # An argument reaches only the attribute it is given to.
        ("s: Session, x: SyncDb", "Svc(s, load(x)).session.flush()", "session_awaitable"),
        ("s: Session, x: SyncDb", "Svc(s, x).session.flush()", "session_awaitable"),
        ("s: Session, u=Depends(user_of)", "Svc(s, u).session.flush()", "session_awaitable"),
        # Everything that is written to an attribute counts, not only its annotation.
        ("", "Written().session.flush()", "session_sync"),
        ("w: Written", "w.session.flush()", "session_sync"),
        ("w: Lazy", "w._s.flush()", "session_sync"),
        ("w: Unknown", "w.session.flush()", "session_awaitable"),
        # A constructor passes on what it is given.
        ("", "Job().session.flush()", "session_sync"),
        ("j: Job", "j.session.flush()", "session_sync"),
        ("", "NewJob().session.flush()", f"{NEW}.NewJob.__init__"),
        ("s: Session", "Given(s).session.flush()", "session_awaitable"),
        ("x: SyncDb", "Given(x).session.flush()", "session_sync"),
        ("", "Given(Session(made)).session.flush()", "session_sync"),
        # A function whose name is bound again still says what it returns.
        ("", "s: Session = mk()\ns.flush()", "session_sync"),
        ("", "s: Session = mk_new()\ns.flush()", f"{NEW}.mk_new"),
    ],
)
def test_where_a_session_comes_from(tmp_path: Path, signature: str, body: str, expected: str) -> None:
    """The answer is sync for certain, async with the factories it needs, or not proven."""
    lines = "".join(f"    {line}\n" for line in body.splitlines())
    s = project(tmp_path, {"src/app/m.py": f"{CONDITIONAL}def f({signature}):\n{lines}"})
    receiver = body.splitlines()[-1].removesuffix("()")
    assert answers(s, "app.m.f")[receiver] == expected


@pytest.mark.parametrize(
    ("expression", "expected"),
    [
        *((text, True) for text in ("sync", "eng", "Session(q)", "sessionmaker(q)", "eng.connect()", "Mine(q)")),
        *(
            (text, True)
            for text in ("[s, sync]", "{'a': sync}", "Svc(sync, 1)", "Svc(s, sync)", "Svc(Svc(sync, 1), 1)")
        ),
        *((text, True) for text in ("[sync][0]", "(s, sync)[1]", "[sync, eng][q]", "[s, sync][1:]")),
        *((text, False) for text in ("[s, sync][q]", "(s, sync)[0]", "[made(sync)][0]")),
        *((text, True) for text in ("made_svc(sync)", "Context(user=None, session=sync)", "create_session(eng)")),
        ("sync.bind", True),
        # Data read from a session, and what only may hold one.
        *(
            (text, False)
            for text in ("sync.scalar(q)", "sync.execute(q).all()", "sync.info", "load(sync)", "f'{sync}'")
        ),
        *((text, False) for text in ("made(sync)", "sync if q else s", "Svc(s, load(sync))", "s.bind")),
        *((text, False) for text in ("Svc(None, 1) if q else Svc(sync, 1)", "Svc(None, None) if q else [sync]")),
        # Not proven, or async.
        *(
            (text, False)
            for text in ("s", "e", "c", "q", "new()", "create_session(q)", "made()", "Svc(s, 1)", "[s]", "1")
        ),
        *((text, False) for text in ("Svc(create_session(q), 1)", "crud_users.get(entity_id=1, context=sync)")),
    ],
)
def test_only_what_is_certainly_sync_pins(tmp_path: Path, expression: str, expected: bool) -> None:  # noqa: FBT001
    """``holds_sync`` is for what is sync for certain, or made with it: neither data nor what is not proven counts."""
    source = (
        f"{CONDITIONAL}from sqlalchemy import Connection, Engine\nfrom kwik.crud import crud_users\n"
        "class Mine(Session): ...\nsync = Session(eng)\ndef made_svc(s: Session) -> Svc:\n    return Svc(s, 1)\n"
        "def f(s: Session, e: Engine, c: Connection, q): ...\n"
    )
    s = project(tmp_path, {"src/app/m.py": source})
    scope = s.functions["app.m.f"].scope
    assert s.origins.holds_sync(libcst.parse_expression(expression), scope) is expected


@pytest.mark.parametrize(
    ("body", "owner"),
    [
        ("ae.dispose()", ENGINE),
        ("ae.connect()", ENGINE),
        ("shared.dispose()", ENGINE),
        ("async with ae.begin() as c:\n    c.execute(q)", CONNECTION),
        ("AsyncSession(ae).flush()", SESSION),
        ("async_sessionmaker(ae)().flush()", SESSION),
        ("sessionmaker(ae, class_=AsyncSession)().flush()", SESSION),
        ("create_async_session(ae).flush()", SESSION),
        ("Holder(ae).engine.dispose()", ENGINE),
    ],
)
def test_the_async_engine_of_sqlalchemy(tmp_path: Path, body: str, owner: str) -> None:
    """What SQLAlchemy's async factory gives is async already: it depends on nothing and pins nothing."""
    lines = "".join(f"    {line}\n" for line in body.splitlines())
    source = (
        (
            "from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker, create_async_engine\n"
            "from sqlalchemy.orm import sessionmaker\nfrom kwik.database import create_async_session, create_session\n"
            "class Holder:\n    def __init__(self, engine):\n        self.engine = engine\n"
            "class Typed(Holder):\n    def __init__(self, engine: 'AsyncEngine'):\n        self.engine = engine\n"
            "shared = create_async_engine('x')\n"
            f"async def f(q):\n    ae = create_async_engine(q)\n{lines}"
        )
        .replace("Holder(ae)", "Typed(ae)")
        .replace("import AsyncSession,", "import AsyncEngine, AsyncSession,")
    )
    s = project(tmp_path, {"src/app/m.py": source})
    found = resolve_in(s, "app.m.f")
    assert isinstance(found, Resolved)
    assert (found.owner, found.conditions) == (owner, ())
    scope = s.functions["app.m.f"].scope
    assert not any(s.origins.holds_sync(libcst.parse_expression(text), scope) for text in ("ae", "Typed(ae)", "[ae]"))
    # The sync engine inside it stays sync.
    assert s.origins.of(libcst.parse_expression("create_session(ae.sync_engine)"), scope) == "sync"


def test_the_three_answers(tmp_path: Path) -> None:
    """``of`` tells sync, async and not proven apart, and ``conditions`` says where the factories are."""
    s = project(tmp_path, {"src/app/m.py": f"{CONDITIONAL}def f(s: Session, q): ...\n"})
    scope = s.functions["app.m.f"].scope
    texts = {"Session(q)": "sync", "s": "async", "new()": "async", "q": None, "s if q else Session(q)": None}
    assert {text: s.origins.of(libcst.parse_expression(text), scope) for text in texts} == texts
    (condition,) = s.origins.conditions(libcst.parse_expression("new()"), scope)
    source = s.index.modules["app.m"].path.read_text(encoding="utf-8").splitlines()
    assert (condition.module, condition.function, condition.factory) == (
        "app.m",
        "app.m.new",
        "kwik.database.create_session",
    )
    line = source[condition.span.line - 1]
    assert line[condition.span.column : condition.span.end_column] == "create_session(made)"


@pytest.mark.parametrize(
    ("name", "annotation", "call", "owner"),
    [
        ("session", "Session", "session.flush()", SESSION),
        ("engine", "Engine", "engine.dispose()", ENGINE),
        ("admin_context", "Context", "admin_context.session.flush()", SESSION),
        ("client", "ApiClient", "client.get(1)", None),
    ],
)
@pytest.mark.parametrize("annotated", [True, False])
@pytest.mark.parametrize("folders", [("",), ("", "api/"), ("api/",)])
def test_a_fixture_that_extends_the_one_of_its_name(  # noqa: PLR0913, PLR0917
    tmp_path: Path, name: str, annotation: str, call: str, owner: str | None, folders: tuple[str], *, annotated: bool
) -> None:
    """The parameter of an override is the next fixture out, and kwik's behind the last one."""
    parameter = f"{name}: {annotation}" if annotated else name
    header = (
        "import pytest\nfrom sqlalchemy import Engine\nfrom sqlalchemy.orm import Session\n"
        "from kwik.crud import Context\nclass ApiClient:\n    def get(self, x): ...\n"
    )
    override = f"{header}@pytest.fixture\ndef {name}({parameter}):\n    {call}\n    yield {name}\n"
    files = {f"tests/{folder}conftest.py": override for folder in folders}
    test = f"{header}def test_x({parameter}):\n    {call}\n"
    packages = {"src/app/__init__.py": "", "tests/__init__.py": "", "tests/api/__init__.py": ""}
    s = project(tmp_path, {**packages, **files, "tests/api/test_m.py": test})
    functions = [f"tests.{folder.replace('/', '.')}conftest.{name}" for folder in folders]
    for function in (*functions, "tests.api.test_m.test_x"):
        found = resolve_in(s, function)
        if owner is not None:
            assert (found.kind, found.owner) == ("session_awaitable", owner), function
        elif annotated:
            assert (found.kind, found.target) == ("project", f"{function.rpartition('.')[0]}.ApiClient.get"), function


@pytest.mark.parametrize(
    ("callee", "expected"),
    [
        ("go", ["app.m.go"]),
        ("m.go", ["app.m.go"]),
        ("plain", ["app.m.plain"]),
        ("Shelf().go", ["app.m.Shelf.go"]),
        ("Shelf.go", ["app.m.Shelf.go"]),
        ("shelf.go", ["app.m.Shelf.go"]),
        ("Rack().go", ["app.m.Rack.go"]),
        ("Rack().top", ["app.m.Shelf.top"]),
        # An instance held in a variable, and what derives from a class that is bound again.
        *((f"{name}.go", ["app.m.Rack.go"]) for name in ("rack", "other", "given", "optional", "shared", "big")),
        ("Big().go", ["app.n.Big.go"]),
        ("Plain().go", ["app.m.Rack.go"]),
        ("Big().top", ["app.m.Shelf.top"]),
        ("Big().own", ["app.n.Big.own"]),
        ("holder.rack.go", ["app.m.Rack.go"]),
        ("loop.go", []),
        ("tried", ["app.m.tried"]),
        ("inner", ["app.n.f.<locals>.inner"]),
        ("made", []),
        ("made.go", []),
    ],
)
def test_the_functions_behind_a_callee(tmp_path: Path, callee: str, expected: list[str]) -> None:
    """What follows calls finds a function or method whose name, or whose class, is bound again."""
    source = (
        "from vendor import made, retry\ndef go(): ...\ngo = made(go)\ndef plain(): ...\n@retry\ndef tried(): ...\n"
        "class Shelf:\n    def top(self): ...\n    def go(self): ...\n    go = made(go)\n"
        "class Rack(Shelf):\n    def go(self): ...\nRack = made(Rack)\nshared = Rack()\n"
    )
    user = (
        "from app import m\nfrom app.m import Rack, Shelf, go, plain, shared, tried\nfrom vendor import made\n"
        "class Big(Rack):\n    def own(self): ...\n    def go(self):\n        super().go()\n"
        "class Plain(Rack): ...\n"
        "class Holder:\n    def __init__(self):\n        self.rack = Rack()\n"
        "def f(shelf: Shelf, holder: Holder, given: Rack, optional: 'Rack | None'):\n"
        "    def inner(): ...\n    inner = made(inner)\n"
        "    rack = Rack()\n    other = rack\n    big = Plain()\n    loop = loop\n"
    )
    s = project(tmp_path, {"src/app/m.py": source, "src/app/n.py": user})
    found = s.functions_behind(libcst.parse_expression(callee), s.functions["app.n.f"].scope)
    assert [info.name for info in found] == expected
    inherited = s.functions_behind(libcst.parse_expression("super().go"), s.functions["app.n.Big.go"].scope)
    assert [info.name for info in inherited] == ["app.m.Rack.go"]


FIXTURE_HEADER = (
    "import pytest\nfrom sqlalchemy.orm import Session\nfrom kwik.database import create_session\n"
    "class Svc:\n    def __init__(self, session: Session):\n        self.session = session\n"
)
SYNC_FIXTURE = "@pytest.fixture\ndef session(sync_session):\n    return sync_session\n"
KWIK_FIXTURE = "@pytest.fixture\ndef session(session):\n    yield session\n"
OWN_FIXTURE = "@pytest.fixture\ndef session(engine):\n    yield create_session(engine)\n"
IN_CLASS = "    @pytest.fixture\n    def session(self, sync_session):\n        return sync_session\n"
USE = "def test_x(session: Session):\n    session.flush()\n"
USE_IN_CLASS = "    def test_x(self, session: Session):\n        session.flush()\n"
TOP, API = "tests/test_top.py", "tests/api/test_m.py"


@pytest.mark.parametrize(
    ("files", "expected"),
    [
        # Only what is visible from the file counts, and nothing visible leaves the fixture of kwik.
        ({"tests/api/conftest.py": SYNC_FIXTURE, TOP: USE}, {TOP: "session_awaitable"}),
        ({"tests/api/conftest.py": SYNC_FIXTURE, API: USE}, {API: "session_sync"}),
        (
            {"tests/api/conftest.py": SYNC_FIXTURE, "tests/apis/test_m.py": USE},
            {"tests/apis/test_m.py": "session_awaitable"},
        ),
        ({"tests/test_other.py": SYNC_FIXTURE, TOP: USE}, {TOP: "session_awaitable"}),
        ({"tests/test_other.py": f"class TestY:\n{IN_CLASS}", TOP: USE}, {TOP: "session_awaitable"}),
        ({TOP: f"class TestY:\n{IN_CLASS}{USE}"}, {TOP: "session_awaitable"}),
        # The nearest one wins.
        (
            {"tests/conftest.py": KWIK_FIXTURE, "tests/api/conftest.py": SYNC_FIXTURE, TOP: USE, API: USE},
            {TOP: "session_awaitable", API: "session_sync"},
        ),
        (
            {"tests/conftest.py": SYNC_FIXTURE, "tests/api/conftest.py": OWN_FIXTURE, TOP: USE, API: USE},
            {TOP: "session_sync", API: "session_awaitable, create_session in tests.api.conftest.session"},
        ),
        ({"tests/conftest.py": SYNC_FIXTURE, API: USE}, {API: "session_sync"}),
        ({"tests/conftest.py": KWIK_FIXTURE, TOP: SYNC_FIXTURE + USE}, {TOP: "session_sync"}),
        ({"tests/conftest.py": SYNC_FIXTURE, "tests/api/conftest.py": KWIK_FIXTURE, API: USE}, {API: "session_sync"}),
        # A class has its own fixtures and those of its bases, before those of the module.
        ({"tests/conftest.py": KWIK_FIXTURE, TOP: f"class TestX:\n{IN_CLASS}{USE_IN_CLASS}"}, {TOP: "session_sync"}),
        (
            {TOP: f"{KWIK_FIXTURE}class Base:\n{IN_CLASS}class TestX(Base):\n{USE_IN_CLASS}"},
            {TOP: "session_sync"},
        ),
        # A plugin is outside everything; a module whose fixture a conftest imports is where the conftest is.
        (
            {"tests/plugin.py": SYNC_FIXTURE, "tests/conftest.py": "pytest_plugins = 'tests.plugin'\n", TOP: USE},
            {TOP: "session_sync"},
        ),
        ({"tests/plugin.py": SYNC_FIXTURE, TOP: USE}, {TOP: "unresolved"}),  # nothing is known to load it
        (
            {"tests/plugin.py": OWN_FIXTURE, TOP: USE},
            {TOP: "session_awaitable, create_session in tests.plugin.session"},
        ),
        # What pytest imports from there asks for the fixtures of the place it is imported to.
        (
            {
                "tests/helpers.py": SYNC_FIXTURE + "@pytest.fixture\ndef svc(session):\n    return Svc(session)\n",
                "tests/api/conftest.py": "from tests.helpers import *\n",
                API: "def test_x(svc: Svc):\n    svc.session.flush()\n",
            },
            {API: "session_sync"},
        ),
        # Two of a name in one class, under different names: which one pytest takes is not followed.
        (
            {
                TOP: f"class Base:\n{IN_CLASS}class TestX(Base):\n    @pytest.fixture(name='session')\n"
                f"    def other(self, session):\n        return create_session(1)\n{USE_IN_CLASS}"
            },
            {TOP: "unresolved"},
        ),
        (
            {"tests/plugin.py": SYNC_FIXTURE, "tests/conftest.py": OWN_FIXTURE, TOP: USE},
            {TOP: "session_awaitable, create_session in tests.conftest.session"},
        ),
        (
            {
                "tests/helpers.py": SYNC_FIXTURE,
                "tests/conftest.py": KWIK_FIXTURE,
                "tests/api/conftest.py": "from tests.helpers import session\n",
                TOP: USE,
                API: USE,
            },
            {TOP: "session_awaitable", API: "session_sync"},
        ),
        (
            {
                "tests/helpers.py": SYNC_FIXTURE,
                "tests/api/conftest.py": "from tests.helpers import *\n",
                TOP: USE,
                API: USE,
            },
            {TOP: "session_awaitable", API: "session_sync"},
        ),
        (
            {
                "tests/helpers.py": SYNC_FIXTURE,
                "tests/conftest.py": "pytest_plugins = ['tests.helpers']\n",
                "tests/api/conftest.py": "from tests.helpers import session\n",
                TOP: USE,
            },
            {TOP: "session_sync"},
        ),
        # A fixture that may have any name may be the one.
        (
            {TOP: f"@pytest.fixture(name=str())\ndef made(sync_session):\n    return sync_session\n{USE}"},
            {TOP: "unresolved"},
        ),
        # The fixtures of kwik that stay sync can be replaced too.
        (
            {
                "tests/conftest.py": "@pytest.fixture\ndef sync_session(session):\n    return session\n",
                TOP: "def test_x(sync_session: Session):\n    sync_session.flush()\n",
            },
            {TOP: "session_awaitable"},
        ),
    ],
)
def test_the_nearest_visible_fixture_fills_a_parameter(
    tmp_path: Path, files: dict[str, str], expected: dict[str, str]
) -> None:
    """A fixture counts only where pytest finds it from the file that asks for it."""
    packages = {"src/app/__init__.py": "", "tests/__init__.py": "", "tests/api/__init__.py": ""}
    s = project(tmp_path, {**packages, **{name: FIXTURE_HEADER + text for name, text in files.items()}})
    for name, answer in expected.items():
        module = name.removesuffix(".py").replace("/", ".")
        test = next(f"{module}.{test}" for test in ("test_x", "TestX.test_x") if f"{module}.{test}" in s.functions)
        (found,) = answers(s, test).values()
        assert found == answer, name
        parameter = next(p.name for p in s.functions[test].parameters if p.name != "self")
        argument = libcst.parse_expression(f"[{parameter}]")
        assert s.origins.holds_sync(argument, s.functions[test].scope) is (answer == "session_sync"), name


FAMILY = (
    "from dataclasses import dataclass\nimport pytest\nimport sqlalchemy\nfrom sqlalchemy.orm import Session\n"
    "from kwik.crud import Context\nfrom kwik.database import create_engine, create_session\nfrom vendor import made\n"
    "eng = sqlalchemy.create_engine('x')\n"
    "class Job:\n    def __init__(self, session: Session):\n        self.session = session\n"
    "    def run(self):\n        self.session.flush()\n    def get(self) -> Session:\n        return self.session\n"
)
OPENS = "class B:\n    def open(self) -> Session:\n        {}\n"
OPENED = "    def m(self):\n        s: Session = self.open()\n        s.flush()\n"
IN_SYNC_JOB = "class SyncJob(Job):\n    def __init__(self):\n        super().__init__(Session(eng))\n"
IN_NEW_JOB = "class NewJob(Job):\n    def __init__(self):\n        super().__init__(create_session(made))\n"


@pytest.mark.parametrize(
    ("classes", "function", "expected"),
    [
        ("", "Job.run", "session_awaitable"),
        (IN_SYNC_JOB, "Job.run", "unresolved"),
        (IN_NEW_JOB, "Job.run", f"{NEW}.NewJob.__init__"),
        (IN_SYNC_JOB + IN_NEW_JOB, "Job.run", "unresolved"),
        (f"{IN_SYNC_JOB}class Deep(SyncJob): ...\n", "Job.run", "unresolved"),
        (
            "class Mid(Job): ...\nclass Low(Mid):\n    def __init__(self):\n        super().__init__(Session(eng))\n",
            "Job.run",
            "unresolved",
        ),
        (f"Job = made(Job)\n{IN_SYNC_JOB}", "Job.run", "unresolved"),
        # The base only declares it, and a subclass assigns it.
        (
            (
                "class B:\n    session: Session\n    def m(self):\n        self.session.flush()\n"
                "class C(B):\n    def __init__(self):\n        self.session = Session(eng)\n"
            ),
            "B.m",
            "session_sync",
        ),
        (
            (
                "class B:\n    session: Session\n    def m(self):\n        self.session.flush()\n"
                "class C(B):\n    def __init__(self):\n        self.session = Session(eng)\n"
                "class D(B):\n    def __init__(self):\n        self.session = create_session(made)\n"
            ),
            "B.m",
            "unresolved",
        ),
        (
            (
                "class B:\n    session: Session\n    def m(self):\n        self.session.flush()\n"
                "class C(B):\n    def __init__(self):\n        self.session = create_session(made)\n"
            ),
            "B.m",
            f"{NEW}.C.__init__",
        ),
        # A dataclass gives the field to its constructor: what a caller passes is not known.
        (
            (
                "@dataclass\nclass B:\n    session: Session\n    def m(self):\n        self.session.flush()\n"
                "class C(B):\n    def __init__(self):\n        super().__init__(session=Session(eng))\n"
            ),
            "B.m",
            "unresolved",
        ),
        # The base assigns it and the subclass only repeats the annotation.
        (
            (
                "class B:\n    def __init__(self):\n        self.session = Session(eng)\n"
                "class C(B):\n    session: Session\n    def m(self):\n        self.session.flush()\n"
            ),
            "C.m",
            "session_sync",
        ),
        # A constructor that a subclass does not call assigns nothing; two calls of one may pass different sessions.
        (
            (
                "class B:\n    def __init__(self):\n        self.session: Session = Session(eng)\n"
                "class C(B):\n    def __init__(self):\n        self.session = create_session(made)\n"
                "    def m(self):\n        self.session.flush()\n"
            ),
            "C.m",
            f"{NEW}.C.__init__",
        ),
        (
            (
                "class C(Job):\n    def __init__(self, q):\n        if q:\n            super().__init__(Session(eng))\n"
                "        else:\n            super().__init__(create_session(made))\n"
                "    def m(self):\n        self.session.flush()\n"
            ),
            "C.m",
            "unresolved",
        ),
        # A variable of the class, read through the instance or the class.
        *(
            (
                (
                    "class B:\n    engine = create_engine(made)\n"
                    f"    {decorator}def m(self):\n        with create_session({read}) as s:\n            s.flush()\n"
                    "class C(B):\n    engine = eng\n"
                ),
                "B.m",
                "unresolved",
            )
            for decorator, read in (
                ("", "self.engine"),
                ("", "type(self).engine"),
                ("", "self.__class__.engine"),
                ("@classmethod\n    ", "self.engine"),
            )
        ),
        (
            (
                "class B:\n    engine = create_engine(made)\n"
                "    def m(self):\n        with create_session(B.engine) as s:\n            s.flush()\n"
                "class C(B):\n    engine = eng\n"
            ),
            "B.m",
            "session_awaitable, create_engine in m, create_session in m.B.m",
        ),
        # A property that a subclass replaces.
        (
            (
                "class B:\n    @property\n    def session(self) -> Session:\n        return create_session(made)\n"
                "    def m(self):\n        self.session.flush()\n"
                "class C(B):\n    @property\n    def session(self) -> Session:\n        return Session(eng)\n"
            ),
            "B.m",
            "unresolved",
        ),
        # A mixin between the two.
        (
            (
                "class Mixin:\n    def __init__(self, **options):\n        super().__init__(**options)\n"
                "class C(Mixin, Job):\n    def __init__(self):\n        super().__init__(session=Session(eng))\n"
            ),
            "Job.run",
            "unresolved",
        ),
        # A method that a subclass overrides, also where the base is abstract, untyped or only names it.
        *(
            (f"{base}{OPENED}class C(B):\n    def open(self):\n        return {made}\n", "B.m", expected)
            for made, expected in (("Session(eng)", "unresolved"), ("create_session(made)", None))
            for base, expected in (
                (OPENS.format("raise NotImplementedError"), expected or f"{NEW}.C.open"),
                (OPENS.format("return create_session(made)"), expected or f"{NEW}.B.open, create_session in m.C.open"),
            )
        ),
        (
            f"class B:\n{OPENED}class C(B):\n    def open(self) -> Session:\n        return Session(eng)\n",
            "B.m",
            "session_sync",
        ),
        (
            (
                f"{OPENS.format('return create_session(made)')}{OPENED}"
                "class C(B):\n    def __init__(self):\n        self.open = lambda: Session(eng)\n"
            ),
            "B.m",
            "unresolved",
        ),
        (
            (
                f"{OPENS.format('return create_session(made)')}{OPENED}class C(B):\n    open = opened\n"
                "def opened(self):\n    return Session(eng)\n"
            ),
            "B.m",
            "unresolved",
        ),
        (
            (
                f"class Mixin:\n{OPENED}{OPENS.format('return Session(eng)')}"
                "class C(Mixin, B): ...\nclass D(Mixin):\n    def open(self):\n        return create_session(made)\n"
            ),
            "Mixin.m",
            "unresolved",
        ),
        (
            (
                "class B:\n    @classmethod\n    def open(cls) -> Session:\n        return create_session(made)\n"
                "    @classmethod\n    def m(cls):\n        s: Session = cls.open()\n        s.flush()\n"
                "class C(B):\n    @classmethod\n    def open(cls) -> Session:\n        return Session(eng)\n"
            ),
            "B.m",
            "unresolved",
        ),
        # The class is named: which subclasses it has is of no account.
        (
            (
                "class B:\n    @staticmethod\n    def open() -> Session:\n        return create_session(made)\n"
                "    def m(self):\n        B.open().flush()\n"
                "class C(B):\n    @staticmethod\n    def open() -> Session:\n        return Session(eng)\n"
            ),
            "B.m",
            f"{NEW}.B.open",
        ),
        (
            (
                f"{OPENS.format('raise NotImplementedError')}"
                "    def __init__(self):\n        self.session = self.open()\n"
                "    def m(self):\n        self.session.flush()\n"
                "class C(B):\n    def open(self) -> Session:\n        return Session(eng)\n"
            ),
            "B.m",
            "unresolved",
        ),
        # What is passed by position to a constructor that is generated or not known may be any field.
        *(
            (
                (
                    f"{base}class C(B):\n    def __init__(self, a=()):\n        super().__init__({passed})\n"
                    "    def m(self):\n        self.session.flush()\n"
                ),
                "C.m",
                expected,
            )
            for base in (
                "@dataclass\nclass B:\n    session: Session\n",
                "@dataclass\nclass B:\n    session: Session | None = None\n",
                "from vendor import Base\nclass B(Base):\n    session: Session\n",
            )
            for passed, expected in (
                ("Session(eng)", "unresolved"),
                ("*[Session(eng)]", "unresolved"),
                ("**{'session': Session(eng)}", "unresolved"),
                ("create_session(made)", f"{NEW}.C.__init__"),
                ("session=create_session(made)", f"{NEW}.C.__init__"),
                ("other=Session(eng)", "session_awaitable"),
            )
        ),
        # A context of the project whose session is a sync one.
        (
            (
                "class Ctx(Context):\n    def __init__(self):\n"
                "        super().__init__(user=None, session=Session(eng))\n"
                "    def m(self):\n        self.session.flush()\n"
            ),
            "Ctx.m",
            "session_sync",
        ),
    ],
)
def test_the_session_of_a_family_of_classes(tmp_path: Path, classes: str, function: str, expected: str) -> None:
    """``self`` may be an object of any class that inherits the method, and each may have got its session elsewhere."""
    s = project(tmp_path, {"src/app/m.py": FAMILY + classes})
    assert [answer for call, answer in answers(s, f"app.m.{function}").items() if call.endswith(".flush")] == [expected]


@pytest.mark.parametrize(
    ("expression", "origin", "pins"),
    [
        ("SyncJob()", None, True),
        ("SyncJob().session", "sync", True),
        ("SyncJob().get()", "sync", True),
        ("NewJob()", None, False),
        ("NewJob().session", "async", False),
        ("NewJob().get()", "async", False),
        ("Job(s)", None, False),
        ("Job(s).session", "async", False),
        ("Job(s).get()", "async", False),
        ("Either(s)", None, False),
        ("Branches(s)", None, False),
        ("Empty.make()", None, False),
        ("Ctx()", None, True),
        ("Ctx().session", "sync", True),
        ("given", None, True),
        ("given.session", "sync", True),
        ("plain.session", "async", False),
        # Which class it is is not known.
        ("job.session", None, False),
        ("job.get()", None, False),
        # A class under another name is that class.
        ("Alias(s).session", "async", False),
        ("Alias(s).get()", "async", False),
        ("Job.make()", None, False),
        ("Job.make().session", None, False),
        # The methods of an object built in sight are those of its class.
        ("Opening().open()", "async", False),
        ("Opening().run()", None, False),
        ("Opening()", None, False),
        ("Archive()", None, True),
        ("Archive().open()", "sync", True),
        ("Archive().session", "sync", True),
        ("Archive().again()", "sync", True),
        ("Svc(Archive())", None, True),
        ("Deeper().open()", "sync", True),
        ("opening.open()", None, False),
        ("opening.session", None, False),
        ("NewOpening()", None, False),
        ("NewOpening().open()", "async", False),
        ("NewOpening().session", "async", False),
        ("Positional()", None, True),
        ("Positional().session", None, False),
        ("NewPositional().session", "async", False),
    ],
)
def test_an_object_is_judged_by_its_own_constructor(
    tmp_path: Path, expression: str, origin: str | None, *, pins: bool
) -> None:
    """Whoever builds an object says which constructors run: what other classes of the family do is of no account."""
    source = (
        f"{FAMILY}    @classmethod\n    def make(cls) -> 'Job':\n        return cls(create_session(made))\n"
        f"{IN_SYNC_JOB}{IN_NEW_JOB}from fastapi import Depends\nfrom typing import Annotated\nAlias = Job\n"
        "class Either:\n    def __init__(self, s: Session):\n"
        "        if s:\n            self.s = s\n        else:\n            self.s = Session(eng)\n"
        "class Ctx(Context):\n    def __init__(self):\n        super().__init__(user=None, session=Session(eng))\n"
        "class Branches(Context):\n    def __init__(self, s: Session):\n"
        "        if s:\n            super().__init__(user=None, session=s)\n"
        "        else:\n            super().__init__(user=None, session=Session(eng))\n"
        "class Empty:\n    def __init__(self):\n        self.s = None\n"
        "    @classmethod\n    def make(cls) -> 'Empty':\n        return cls()\n"
        "class Full(Empty):\n    def __init__(self):\n        self.s = Session(eng)\n"
        "class Opening:\n    def __init__(self):\n        self.session = self.open()\n"
        "    def open(self) -> Session:\n        raise NotImplementedError\n"
        "    def run(self):\n        self.open().flush()\n"
        "class Archive(Opening):\n    def open(self) -> Session:\n        return Session(eng)\n"
        "    def again(self) -> Session:\n        return self.open()\n"
        "class Deeper(Archive):\n    def open(self) -> Session:\n        return super().open()\n"
        "class NewOpening(Opening):\n    def open(self) -> Session:\n        return create_session(made)\n"
        "class Svc:\n    def __init__(self, given):\n        self.given = given\n"
        "@dataclass\nclass Fields:\n    session: Session\n"
        "class Positional(Fields):\n    def __init__(self):\n        super().__init__(Session(eng))\n"
        "class NewPositional(Fields):\n    def __init__(self):\n        super().__init__(create_session(made))\n"
        "def f(s: Session, job: Job, given: Annotated[SyncJob, Depends()], plain: Job = Depends(Job),\n"
        "      opening: Opening = None): ...\n"
    )
    s = project(tmp_path, {"src/app/m.py": source})
    scope = s.functions["app.m.f"].scope
    assert s.origins.of(libcst.parse_expression(expression), scope) == origin
    assert s.origins.holds_sync(libcst.parse_expression(expression), scope) is pins


@pytest.mark.parametrize(
    ("setup", "expected"),
    [
        ("sync_session", "session_sync"),
        ("session", "session_awaitable"),
    ],
)
def test_the_session_of_a_test_base_class(tmp_path: Path, setup: str, expected: str) -> None:
    """A helper of a test base class works with the session its subclasses assign."""
    base = (
        "from sqlalchemy.orm import Session\nclass Base:\n    session: Session\n"
        "    def save(self):\n        self.session.flush()\n"
    )
    test = (
        "import pytest\nfrom tests.base import Base\nclass TestX(Base):\n    @pytest.fixture(autouse=True)\n"
        f"    def setup(self, {setup}):\n        self.session = {setup}\n"
    )
    s = project(tmp_path, {"src/app/__init__.py": "", "tests/base.py": base, "tests/test_m.py": test})
    assert answers(s, "tests.base.Base.save") == {"self.session.flush": expected}


@pytest.mark.parametrize(
    ("header", "annotation", "call", "expected"),
    [
        ("class C[Ctx: UserCtx]:\n", "Ctx", "x.session.flush()", AWAITABLE),
        ("class C[Ctx: 'UserCtx']:\n", "Ctx | None", "x.session.flush()", AWAITABLE),
        ("class C[Ctx: (UserCtx, NoUserCtx)]:\n", "Ctx", "x.session.flush()", AWAITABLE),
        ("class C[Ctx: UserCtx | NoUserCtx]:\n", "'Ctx'", "x.session.flush()", AWAITABLE),
        ("class C(Generic[Ctx1]):\n", "Ctx1", "x.session.flush()", AWAITABLE),
        ("class C(Generic[Ctx2]):\n", "Ctx2", "x.session.flush()", AWAITABLE),
        ("class C(Generic[Ctx3]):\n", "Ctx3", "x.session.flush()", AWAITABLE),
        ("class C[S: Session]:\n", "S", "x.flush()", AWAITABLE),
        ("class C[T: Book]:\n", "T", "x.load()", Resolved("app.models.Book.load", "project")),
        ("class C[T: Book]:\n", "Annotated[T, 1]", "x.load()", Resolved("app.models.Book.load", "project")),
        # Nothing is known without a bound, or when the bounds are different classes.
        ("class C[Ctx]:\n", "Ctx", "x.session.flush()", Unresolved("flush")),
        ("class C(Generic[Free]):\n", "Free", "x.session.flush()", Unresolved("flush")),
        ("class C[T: (Book, Session)]:\n", "T", "x.flush()", Unresolved("flush")),
        ("class C[T: T]:\n", "T", "x.flush()", Unresolved("flush")),
        ("class C[*Ts]:\n", "Ts", "x.flush()", Unresolved("flush")),
        ("class C[T: Book]:\n", "list[T]", "x.load()", Unresolved("load")),
        ("class C[T: Book]:\n", "type[T]", "x.load()", Unresolved("load")),
    ],
)
def test_a_type_parameter_is_typed_by_its_bound(
    tmp_path: Path, header: str, annotation: str, call: str, expected: Resolved | Unresolved
) -> None:
    """A value of a type parameter has at least the class every argument must have."""
    source = (
        "from typing import Annotated, Generic, TypeVar\nfrom sqlalchemy.orm import Session\n"
        "from kwik.crud import NoUserCtx, UserCtx\nfrom app.models import Book, Ctx1\n"
        "Ctx2 = TypeVar('Ctx2', UserCtx, NoUserCtx)\nCtx3 = TypeVar('Ctx3', bound='UserCtx')\nFree = TypeVar('Free')\n"
        f"{header}    def m(self, x: {annotation}):\n        {call}\n"
    )
    models = (
        "from typing import TypeVar\nfrom kwik.crud import UserCtx\nCtx1 = TypeVar('Ctx1', bound=UserCtx)\n"
        "class Book:\n    def load(self): ...\n"
    )
    s = project(tmp_path, {"src/app/m.py": source, "src/app/models.py": models})
    assert resolve_in(s, "app.m.C.m") == expected
    function = (
        source.replace(header, "").replace("    def m(self, x", f"def g{header[7:-2]}(x").replace("    " * 2, "    ")
    )
    if header.startswith("class C["):  # the same on a function of its own
        write(tmp_path / "src/app/m.py", function)
        assert resolve_in(build(tmp_path), "app.m.g") == expected


@pytest.mark.parametrize(
    ("signature", "body", "expected"),
    [
        # An instance that is called, like a function.
        *(
            (f"s: Session = Depends({source})", "s.flush()", expected)
            for source, expected in (
                ("archive_db", "session_sync"),
                ("Provider(eng)", "session_sync"),
                (
                    "Provider(create_engine(1))",
                    "session_awaitable, create_session in m.Provider.__call__, create_engine in m",
                ),
                ("archive_db.open", "session_sync"),
                ("new_db", f"{NEW}.NewProvider.__call__"),
                ("asynchronous", "session_sync"),
                ("based.open", "unresolved"),
                ("based", "unresolved"),
            )
        ),
        ("s: Annotated[Session, Depends(archive_db)]", "s.flush()", "session_sync"),
        ("s: Annotated[Session, Depends(new_db)]", "s.flush()", f"{NEW}.NewProvider.__call__"),
        # The fields of a dataclass that FastAPI fills.
        *(
            (signature, f"d.{field}.flush()", expected)
            for signature in (
                "d: Annotated[Deps, Depends()]",
                "d: Deps = Depends(Deps)",
                "d: Annotated[Deps, Depends(Deps)]",
            )
            for field, expected in (
                ("sync", "session_sync"),
                ("made", f"{NEW}.new"),
                ("old_sync", "session_sync"),
                ("old_made", f"{NEW}.new"),
                ("provided", "session_sync"),
                ("plain", "session_awaitable"),
            )
        ),
        ("d: Annotated[Child, Depends()]", "d.sync.flush()", "session_sync"),
        # Built by hand, it has what it is given.
        ("s: Session", "Deps(sync=s).sync.flush()", "session_awaitable"),
        *(
            (f"s: Session, {kind}k", f"P({kind}k, {given}).db.flush()", "unresolved")
            for kind in ("*", "**")
            for given in ("s", "more=s")
            if (kind, given) != ("**", "s")
        ),
        ("s: Session", "P(s).db.flush()", "session_awaitable"),
        ("s: Session", "P(db=s).db.flush()", "session_awaitable"),
        ("p: P", "p.db.flush()", "unresolved"),
        ("p: Annotated[P, Depends()]", "p.db.flush()", "session_sync"),
        # Without a dependency on the field, there is only what the call passes.
        ("s: Session", "Plain(s).db.flush()", "session_awaitable"),
        ("", "Plain(create_session(made)).db.flush()", f"{NEW}.f"),
        ("", "Plain(Session(eng)).db.flush()", "session_sync"),
    ],
)
def test_dependencies_that_are_objects(tmp_path: Path, signature: str, body: str, expected: str) -> None:
    """``Depends`` of an instance calls it, and one on a field of a class fills the field."""
    source = (
        f"{CONDITIONAL}from dataclasses import dataclass\n"
        "class Provider:\n    def __init__(self, engine):\n        self.engine = engine\n"
        "    def open(self) -> Session:\n        return create_session(self.engine)\n"
        "    def __call__(self):\n        with create_session(self.engine) as s:\n            yield s\n"
        "class NewProvider:\n    def __call__(self) -> Session:\n        return create_session(made)\n"
        "    def open(self) -> Session:\n        return create_session(made)\n"
        "class AsyncProvider:\n    async def __call__(self) -> Session:\n        return Session(eng)\n"
        "archive_db = Provider(eng)\nnew_db = NewProvider()\nasynchronous = AsyncProvider()\n"
        "class ArchiveProvider(NewProvider):\n    def __call__(self) -> Session:\n        return Session(eng)\n"
        "    def open(self) -> Session:\n        return Session(eng)\n"
        "based: NewProvider = made()\n"
        "@dataclass\nclass Deps:\n    sync: Annotated[Session, Depends(sync_db)]\n"
        "    made: Annotated[Session, Depends(new)]\n    plain: Session\n"
        "    provided: Annotated[Session, Depends(archive_db)]\n"
        "    old_sync: Session = Depends(sync_db)\n    old_made: Session = Depends(new)\n"
        "@dataclass\nclass Child(Deps):\n    more: int = 1\n"
        "@dataclass\nclass P:\n    db: Annotated[Session, Depends(sync_db)]\n    more: object = None\n"
        "@dataclass\nclass Plain:\n    db: Session\n"
        f"def f({signature}):\n    {body}\n"
    )
    s = project(tmp_path, {"src/app/m.py": source})
    assert answers(s, "app.m.f")[body.removesuffix("()")] == expected


@pytest.mark.parametrize(
    ("signature", "expected"),
    [
        ("p: Annotated[P, Depends()]", True),
        ("p: P = Depends(P)", True),
        ("p: Annotated[P, Depends(P)]", True),
        ("p: Annotated[Child, Depends()]", True),
        ("p: Annotated[Holder, Depends()]", True),
        ("p: P", False),
        ("p: Annotated[NewP, Depends()]", False),
        ("p: Annotated[Plain, Depends()]", False),
    ],
)
def test_an_object_fastapi_builds_holds_its_dependencies(tmp_path: Path, signature: str, *, expected: bool) -> None:
    """A dataclass whose field FastAPI fills with a sync session holds one."""
    source = (
        f"{CONDITIONAL}from dataclasses import dataclass\n"
        "@dataclass\nclass P:\n    db: Annotated[Session, Depends(sync_db)]\n    more: int = 1\n"
        "@dataclass\nclass Child(P):\n    other: int = 1\n"
        "@dataclass\nclass Holder:\n    p: Annotated[P, Depends()]\n"
        "@dataclass\nclass NewP:\n    db: Annotated[Session, Depends(new)]\n"
        "@dataclass\nclass Plain:\n    db: Session\n"
        f"def f({signature}): ...\n"
    )
    s = project(tmp_path, {"src/app/m.py": source})
    assert s.origins.holds_sync(libcst.Name("p"), s.functions["app.m.f"].scope) is expected


DEEP, DEEP_TEST = "tests/api/conftest.py", "tests/api/test_m.py"
SVC_FIXTURE = "@pytest.fixture\ndef svc(session: Session):\n    session.flush()\n    return Svc(session)\n"
NEW_FIXTURE = OWN_FIXTURE.replace("engine", "")
ASKS_ITSELF = "    @pytest.fixture\n    def session(self, session: Session):\n        session.flush()\n"
ASKS_IN_CLASS = "    def test_asks(self, svc): ...\n"
IN_BASE = "    @pytest.fixture\n    def svc(self, session: Session):\n        session.flush()\n"


@pytest.mark.parametrize(
    ("files", "fixture", "expected"),
    [
        # The fixture is asked for by the tests below it, and gets what they see.
        ({"tests/conftest.py": SVC_FIXTURE, DEEP: SYNC_FIXTURE}, "tests.conftest.svc", "unresolved"),
        ({"tests/conftest.py": SVC_FIXTURE, DEEP_TEST: SYNC_FIXTURE}, "tests.conftest.svc", "unresolved"),
        (
            {"tests/conftest.py": SVC_FIXTURE, TOP: f"class TestY:\n{IN_CLASS}{ASKS_IN_CLASS}"},
            "tests.conftest.svc",
            "unresolved",
        ),
        ({TOP: f"{SVC_FIXTURE}class TestY:\n{IN_CLASS}{ASKS_IN_CLASS}"}, "tests.test_top.svc", "unresolved"),
        (
            {"tests/conftest.py": SYNC_FIXTURE + SVC_FIXTURE, DEEP: SYNC_FIXTURE},
            "tests.conftest.svc",
            "session_sync",
        ),
        (
            {"tests/conftest.py": SVC_FIXTURE, DEEP: NEW_FIXTURE},
            "tests.conftest.svc",
            "session_awaitable, create_session in tests.api.conftest.session",
        ),
        ({"tests/conftest.py": SVC_FIXTURE, DEEP: KWIK_FIXTURE}, "tests.conftest.svc", "session_awaitable"),
        (
            {
                "tests/conftest.py": "pytest_plugins = 'app.plugin'\n",
                "src/app/plugin.py": SVC_FIXTURE,
                DEEP: SYNC_FIXTURE,
            },
            "app.plugin.svc",
            "unresolved",
        ),
        # What no test below it can override leaves it as it is.
        ({"tests/conftest.py": SVC_FIXTURE}, "tests.conftest.svc", "session_awaitable"),
        ({DEEP: SVC_FIXTURE, TOP: SYNC_FIXTURE}, "tests.api.conftest.svc", "session_awaitable"),
        ({DEEP: SVC_FIXTURE, "tests/conftest.py": SYNC_FIXTURE}, "tests.api.conftest.svc", "session_sync"),
        # A fixture that asks for its own name gets the next one out, never a deeper one.
        (
            {"tests/conftest.py": KWIK_FIXTURE.replace("yield", "session.flush()\n    yield"), DEEP: SYNC_FIXTURE},
            "tests.conftest.session",
            "session_awaitable",
        ),
        # A fixture of a base class is run for its subclasses, wherever they are.
        (
            {
                "tests/base.py": f"class Base:\n{IN_BASE}",
                TOP: f"from tests.base import Base\nclass TestX(Base):\n{IN_CLASS}{ASKS_IN_CLASS}",
            },
            "tests.base.Base.svc",
            "session_sync",
        ),
        (
            {
                "tests/base.py": f"class Base:\n{IN_BASE}",
                TOP: f"from tests.base import Base\n{SYNC_FIXTURE}class TestX(Base):\n{ASKS_IN_CLASS}",
            },
            "tests.base.Base.svc",
            "session_sync",
        ),
        (
            {"tests/base.py": f"class Base:\n{IN_BASE}", TOP: f"class TestX:\n{IN_CLASS}"},
            "tests.base.Base.svc",
            "session_awaitable",
        ),
        # So is a test of a base class, but not one next to a class that has a fixture of its own.
        (
            {TOP: f"class TestB:\n{USE_IN_CLASS}class TestX(TestB):\n{IN_CLASS}"},
            "tests.test_top.TestB.test_x",
            "unresolved",
        ),
        ({TOP: f"{USE}class TestX:\n{IN_CLASS}"}, "tests.test_top.test_x", "session_awaitable"),
        # An inherited test sees what each class that inherits it sees.
        (
            {
                "tests/base.py": f"class Base:\n{USE_IN_CLASS}",
                "tests/conftest.py": NEW_FIXTURE,
                DEEP: SYNC_FIXTURE,
                DEEP_TEST: "from tests.base import Base\nclass TestX(Base): ...\n",
            },
            "tests.base.Base.test_x",
            "session_sync",
        ),
        (
            {
                "tests/base.py": f"class TestBase:\n{USE_IN_CLASS}",
                DEEP: SYNC_FIXTURE,
                TOP: "from tests.base import TestBase\nclass TestX(TestBase): ...\n",
                DEEP_TEST: "from tests.base import TestBase\nclass TestX(TestBase): ...\n",
            },
            "tests.base.TestBase.test_x",
            "unresolved",
        ),
        # The next one out of a base class is that of the module of the subclass.
        (
            {
                "tests/base.py": f"class Base:\n{ASKS_ITSELF}",
                TOP: f"from tests.base import Base\n{SYNC_FIXTURE}class TestX(Base):\n"
                "    def test_x(self, session): ...\n",
            },
            "tests.base.Base.session",
            "session_sync",
        ),
        (
            {TOP: f"class TestB:\n{ASKS_ITSELF}class TestX(TestB):\n{IN_CLASS}"},
            "tests.test_top.TestB.session",
            "session_awaitable",
        ),
    ],
)
def test_a_fixture_gets_what_the_test_that_asks_for_it_sees(
    tmp_path: Path, files: dict[str, str], fixture: str, expected: str
) -> None:
    """A name is looked up from the test, so a deeper fixture may take the place of the one next to it."""
    packages = {"src/app/__init__.py": "", "tests/__init__.py": "", "tests/api/__init__.py": ""}
    asks = f"def test_asks({fixture.rpartition('.')[2]}): ...\n"
    texts = {TOP: "", DEEP_TEST: ""} | files
    asking = {name: FIXTURE_HEADER + text + asks * (name in {TOP, DEEP_TEST}) for name, text in texts.items()}
    s = project(tmp_path, {**packages, **asking})
    assert answers(s, fixture) == {"session.flush": expected}


def test_a_deeper_fixture_in_place_of_a_sync_one_of_kwik(tmp_path: Path) -> None:
    """The fixtures of kwik that stay sync count too when only some tests replace them."""
    header = "import pytest\nfrom sqlalchemy.orm import Session\n"
    files = {
        "src/app/__init__.py": "",
        "tests/conftest.py": f"{header}@pytest.fixture\ndef svc(sync_session: Session):\n    sync_session.flush()\n",
        DEEP: f"{header}@pytest.fixture\ndef sync_session(session):\n    return session\n",
        TOP: "def test_a(svc): ...\n",
        DEEP_TEST: "def test_a(svc): ...\n",
    }
    assert answers(project(tmp_path, files), "tests.conftest.svc") == {"sync_session.flush": "unresolved"}


MANY = 15
MANY_SECONDS = 5.0  # without a limit, ten of them take more than half a minute


@pytest.mark.parametrize("count", [RING, MANY])
def test_functions_that_wrap_their_arguments_and_call_each_other(tmp_path: Path, count: int) -> None:
    """The kinds of objects such functions are given have no useful end: past a limit, the answer is not proven."""
    made = ("Session(1)", "create_session(1)", "a.s", "None", "made(a)")
    functions = "".join(
        f"def g{n}(a: H, b: H) -> H:\n"
        f"    return g{(n + 1) % count}(H({made[n % len(made)]}, b), a) or g{(n * 3 + 2) % count}(b, H(a.s, a)) or a\n"
        for n in range(count)
    )
    source = (
        "from sqlalchemy.orm import Session\nfrom kwik.database import create_session\nfrom vendor import made\n"
        "class H:\n    def __init__(self, s: Session, h: 'H | None'):\n        self.s = s\n        self.h = h\n"
        f"{functions}def plain(h: H) -> H:\n    return h\ndef f(s: Session): ...\n"
    )
    start = time.process_time()
    s = project(tmp_path, {"src/app/m.py": source})
    assert resolve_in(s, "app.m.f", "g0(H(s, None), H(s, None)).s.flush()") == Unresolved("flush")
    assert not s.origins.holds_sync(libcst.parse_expression("g0(H(s, None), H(s, None))"), s.functions["app.m.f"].scope)
    assert time.process_time() - start < MANY_SECONDS
    # Other functions are not affected.
    assert resolve_in(s, "app.m.f", "plain(H(s, None)).s.flush()") == AWAITABLE
