"""Tests for call resolution: what the target of a call provably is."""

import time
from pathlib import Path

import pytest
from kwik_migrate.convert.manifest import Manifest
from kwik_migrate.convert.resolve import Resolved, Unresolved, resolve_call

from tests.conftest import write

from .conftest import last_call, project, resolve_in, resolve_snippet, symbol_row

AUTOCRUD = "kwik.crud.autocrud.AutoCRUD"
CHAIN = 40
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
        ("ctx: Any", "ctx.session.flush()", Resolved("flush", "session_awaitable"), SESSION),
        ("ctx: Repo", "ctx.other.flush()", Unresolved("flush"), None),
        ("ctx: Store", "ctx.session.flush()", Unresolved("flush"), None),
        ("other", "other.session.flush()", Unresolved("flush"), None),
        ("s: Session", "s.query(q)", Resolved("query", "session_unknown"), SESSION),
        ("s: Session", "s.begin()", Resolved("begin", "session_sync"), SESSION),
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
        # Nothing makes these sessions async: only a call of a factory in a converted function is rewritten.
        ("", "shared.flush()", Unresolved("flush"), None),
        ("", "shared_async.flush()", Resolved("flush", "session_awaitable"), SESSION),
        ("e", "with Session(e) as s:\n    s.flush()", Unresolved("flush"), None),
        ("e", "with sessionmaker(e)() as s:\n    s.flush()", Unresolved("flush"), None),
        ("e", "with create_session_factory(e)() as s:\n    s.flush()", Unresolved("flush"), None),
        ("s: Mine", "s.flush()", Unresolved("flush"), None),
        ("", "with session_scope(session=shared) as s:\n    s.flush()", Unresolved("flush"), None),
        ("e", "s = create_session(e)\ndef inner():\n    s.flush()", Unresolved("flush"), None),
        # Attributes: what the constructor is given, not what it opens itself.
        ("r: Repo", "r.session.flush()", Resolved("flush", "session_awaitable"), SESSION),
        ("r: Repo", "r.declared.flush()", Resolved("flush", "session_awaitable"), SESSION),
        ("r: Repo", "r.opened.flush()", Unresolved("flush"), None),
        ("r: Repo", "r.local.flush()", Unresolved("flush"), None),
        # Subclasses of an async class: their own members first.
        ("s: Own", "s.commit()", Resolved("commit", "session_awaitable"), SESSION),
        ("s: Own", "s.refresh(q)", Resolved("app.m.Own.refresh", "project"), None),
        ("s: Own", "s.flush()", Unresolved("flush"), None),
        # Engines and connections.
        ("e: AsyncEngine", "e.dispose()", Resolved("dispose", "session_awaitable"), ENGINE),
        ("e: AsyncEngine", "e.connect()", Resolved("connect", "session_awaitable"), ENGINE),
        ("e: AsyncEngine", "e.begin()", Resolved("begin", "session_sync"), ENGINE),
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
    s = project(tmp_path, {"src/app/m.py": source})
    found = resolve_in(s, "app.m.f.<locals>.inner" if "def inner" in body else "app.m.f")
    assert found == expected
    assert getattr(found, "owner", None) == owner


def test_a_session_with_many_paths_to_its_origin(tmp_path: Path) -> None:
    """Each step to the origin of a session is followed once."""
    steps = "".join(f"    s{number + 1} = s{number} or (s{number} if q else s{number})\n" for number in range(CHAIN))
    source = f"from sqlalchemy.orm import Session\ndef f(s0: Session, q):\n{steps}    s{CHAIN}.flush()\n"
    start = time.perf_counter()
    s = project(tmp_path, {"src/app/m.py": source})
    assert resolve_in(s, "app.m.f") == Resolved("flush", "session_awaitable")
    assert time.perf_counter() - start < CHAIN_SECONDS


def test_super_in_a_session_class(tmp_path: Path) -> None:
    """``super()`` reaches the methods of SQLAlchemy's class through kwik's."""
    s = project(tmp_path, {"src/app/m.py": SESSION_HEADER + STORE})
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
    ],
)
def test_the_sync_session_fixture_is_never_awaited(tmp_path: Path, body: str, annotation: str) -> None:
    """The fixture decides, not the annotation; the ``session`` fixture is the async one."""
    header = (
        "from sqlalchemy.orm import Session\nfrom sqlalchemy.ext.asyncio import AsyncSession\n"
        "from kwik.database import session_scope\n"
        "class Holder:\n    def __init__(self, session):\n        self.session = session\n"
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
        assert resolve_in(s, "tests.test_m.test_session") == Resolved("execute", "session_awaitable")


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
    "else:\n    def twice():\n        plain()\n    def mixed(): ...\n    async def both(): ...\n"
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
    "def f(plain_, sessions: AuthSessions, memory: InMemoryAuthSessionStore, c: Child, ctx):\n"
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
