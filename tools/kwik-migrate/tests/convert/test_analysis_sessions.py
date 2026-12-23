"""Tests for sessions of both kinds, in containers, closures and transactions, and for connections and engines."""

from pathlib import Path

import pytest
from kwik_migrate.convert.analysis import Analysis
from kwik_migrate.convert.resolve import Resolved

from .conftest import resolve_in
from .snippets import KWIK, READ, ROUTE, awaited, blocked, codes, names, source_analysis

ENGINES = (
    "from sqlalchemy import Engine\nfrom sqlalchemy.ext.asyncio import AsyncEngine, create_async_engine\n"
    "from sqlalchemy.orm import sessionmaker\nengine = create_engine(1)\n"
)
USED = f"{ROUTE}create_session(engine).flush()\n"
COPY = "def copy(src: Session, dst: Session):\n    dst.add(src.scalar(1))\n    dst.commit()\n"
REPO = (
    "class Repo:\n    def __init__(self, session: Session):\n        self.session = session\n"
    "        self.old = Session(eng)\n    def go(self):\n        self.session.add(self.old.scalar(1))\n"
    "        self.session.commit()\n"
)


def retyped(analysis: Analysis) -> dict[str, tuple[str, ...]]:
    """Return the table of the annotations of functions, without the module they are in."""
    return {name.removeprefix("app.m."): found for name, found in analysis.retyped_functions.items()}


# -- a sync session and an async one ---------------------------------------------------------------------------


@pytest.mark.parametrize(
    ("source", "name", "given"),
    [
        (
            f"{COPY}{ROUTE}old = Session(eng)\n    copy(old, session)\n",
            "copy",
            ["`old` (`Session(eng)` in `app.m.route`) is sync", "`session` is async"],
        ),
        (
            f"{REPO}{ROUTE}Repo(session).go()\n",
            "Repo.go",
            [
                "`Repo(session).old` (`Session(eng)` in `app.m.Repo.__init__`) is sync",
                "`Repo(session).session` is async",
            ],
        ),
        (
            f"{COPY.replace('def ', 'async def ')}{ROUTE}copy(Session(eng), session)\n",
            "copy",
            ["`Session(eng)` is sync", "`session` is async"],
        ),
        (
            f"def many(*all: Session):\n    for s in all:\n        s.flush()\n{ROUTE}many(session, Session(eng))\n",
            "many",
            ["`Session(eng)` is sync", "`session` is async"],
        ),
        (
            (
                "def many(all: list[Session]):\n    for s in all:\n        s.flush()\n"
                f"{ROUTE}many([session, Session(eng)])\n    many([Session(eng)])\n"
            ),
            "many",
            ["`[session, Session(eng)][...]` is one or the other"],
        ),
    ],
)
def test_a_call_with_a_session_of_either_kind(tmp_path: Path, source: str, name: str, given: list[str]) -> None:
    """The function is on both sides because of one call, and its one finding names the two sessions."""
    a = source_analysis(tmp_path, source)
    assert f"app.m.{name}" in a.split_needed
    assert name not in names(a)
    [entry] = [entry for entry in a.entries if entry.code == "CV020"]
    assert f"`app.m.{name}` gets a sync session and an async one from one call in `app.m.route`" in entry.message
    assert all(text in entry.message for text in given)
    assert {code for _, code in blocked(a)} == {"CV020"}


def test_a_call_with_sessions_that_both_stay_sync(tmp_path: Path) -> None:
    """The factory of the second one is not rewritten, since nothing async needs it."""
    a = source_analysis(tmp_path, f"{COPY}{ROUTE}copy(Session(eng), create_session(create_engine(1)))\n")
    assert (a.to_async, a.split_needed, a.blocked, a.entries) == (frozenset(), {}, (), ())


KNOWN = (
    "class Repo:\n    def __init__(self, session: Session):\n        self.session = session\n"
    "    def copy_from(self, old: Session):\n        self.session.add(old.scalar(1))\n        self.session.commit()\n"
)
RUN = "    def run(self):\n        self.copy_from(Session(eng))\n"
SERVICE = (
    "class Service:\n    def __init__(self, {0}):\n        self.size = 1\n        self.{1} = {1}\n"
    "    def copy_from(self, old: Session):\n        old.flush()\n        self.{1}.session.commit()\n"
)
BOOKS = "class Books:\n    def copy(self, ctx: Context, old: Session):\n        ctx.session.add(old.scalar(1))\n"


FROM_OLD = "{}.copy_from(Session(eng))\n"


@pytest.mark.parametrize(
    ("source", "use", "name", "given"),
    [
        (f"{KNOWN}{RUN}", "r: Repo):\n    r.run()\n", "Repo.copy_from", "self.session"),
        (KNOWN, f"r: Repo):\n    {FROM_OLD.format('r')}", "Repo.copy_from", "r.session"),
        (f"{KNOWN}class More(Repo): ...\n", f"r: More):\n    {FROM_OLD.format('r')}", "Repo.copy_from", "r.session"),
        (
            f"{KNOWN}{RUN}".replace("def copy", "async def copy"),
            "r: Repo):\n    r.run()\n",
            "Repo.copy_from",
            "self.session",
        ),
        (
            f"{KNOWN}def copy(repo: Repo, old: Session):\n    repo.session.add(old.scalar(1))\n",
            "r: Repo):\n    copy(r, old=Session(eng))\n",
            "copy",
            "r.session",
        ),
        (BOOKS, "ctx: Context):\n    Books().copy(ctx, Session(eng))\n", "Books.copy", "ctx.session"),
        (
            f"{KNOWN}{SERVICE.format('repo: Repo', 'repo')}",
            f"s: Service):\n    {FROM_OLD.format('s')}",
            "Service.copy_from",
            "s.repo.session",
        ),
        (
            SERVICE.format("ctx: Context", "ctx"),
            f"s: Service):\n    {FROM_OLD.format('s')}",
            "Service.copy_from",
            "s.ctx.session",
        ),
        (
            SERVICE.format("ctx: Context", "ctx"),
            f"ctx: Context):\n    {FROM_OLD.format('Service(ctx)')}",
            "Service.copy_from",
            "Service(ctx).ctx.session",
        ),
    ],
)
def test_an_object_that_only_its_class_gives_an_async_session(
    tmp_path: Path, source: str, use: str, name: str, given: str
) -> None:
    """It counts like one that is made in sight: with a sync session next to it, the call gives one of each."""
    a = source_analysis(tmp_path, f"{source}def use({use}{ROUTE}use(made())\n")
    assert f"app.m.{name}" in a.split_needed
    [entry] = a.entries
    assert (entry.code, "from one call in" in entry.message) == ("CV020", True)
    assert f"`Session(eng)` is sync, and `{given}` is async" in entry.message
    assert {code for _, code in blocked(a)} == {"CV020"}


@pytest.mark.parametrize(
    "init",
    [
        "        self.session = Session(eng)\n",
        "        self.session = made()\n",
        "        self.other: Other = made()\n        self.session = Session(eng)\nclass Other:\n    old: 'Repo'\n",
    ],
)
def test_an_object_whose_class_has_no_async_session(tmp_path: Path, init: str) -> None:
    """The function is on the sync side alone, also when the classes lead to each other."""
    source = "class Repo:\n    def copy_from(self, old: Session):\n        self.session.add(old.scalar(1))\n"
    source += f"    def __init__(self):\n{init}{ROUTE}session.flush()\n    use(made())\n"
    a = source_analysis(tmp_path, f"{source}def use(repo: Repo):\n    repo.copy_from(Session(eng))\n")
    assert (names(a), a.pinned) == ({"route"}, {"app.m.Repo.copy_from": "app.m.use"})
    assert (a.blocked, a.entries) == ((), ())


UNIT = (
    "class Unit:\n    def __init__(self, session: Session):\n        self.session = session\n"
    "    def run(self):\n        self.session.flush()\n        self.copy(Session(eng))\n"
)


COPY_OLD = "def copy(self, old: Session):\n        "


@pytest.mark.parametrize(
    "methods",
    [
        [f"{COPY_OLD}return old.scalar(1)\n"],
        [
            f"{COPY_OLD}self.rows = old.scalar(1)\n        return self.name, self.other(old)\n",
            "def other(self, old: Session):\n        old.flush()\n",
        ],
        ["@staticmethod\n", "def copy(old: Session):\n        return old.scalar(1)\n"],
        ["@classmethod\n", "def copy(cls, old: Session):\n        return old.scalar(1)\n"],
        [
            f"{COPY_OLD}with self.archive() as s:\n            self.write(s)\n",
            "def archive(self):\n        return Session(eng)\n",
            "def write(self, s: Session):\n        s.flush()\n",
        ],
    ],
)
def test_a_sync_session_that_a_method_uses_alone(tmp_path: Path, methods: list[str]) -> None:
    """That its object has an async one as well is no matter: the method stays sync, and is right."""
    copy = "".join(f"    {method}" for method in methods)
    a = source_analysis(tmp_path, f"{UNIT}{copy}{ROUTE}Unit(session).run()\n")
    assert (names(a), a.entries, a.split_needed) == ({"Unit.run", "route"}, (), {})
    assert awaited(a) == ["self.session.flush()", "Unit(session).run()"]
    # So is the sync session of an object with one of each.
    both = "class Both:\n    def __init__(self, session: Session, old: Session):\n        self.session = session\n"
    both += "        self.old = old\n    def go(self):\n        self.old.flush()\n"
    a = source_analysis(tmp_path, f"{both}{ROUTE}session.flush()\n    Both(session, Session(eng)).go()\n")
    assert (names(a), a.entries) == ({"route"}, ())
    # And a function that gets a context for something else.
    count = "def count(ctx: Context, old: Session):\n    return old.scalar(ctx.user)\n"
    a = source_analysis(tmp_path, f"{count}{ROUTE}session.flush()\n    count(ctx, Session(eng))\n")
    assert (names(a), a.entries) == ({"route"}, ())


@pytest.mark.parametrize(
    "methods",
    [
        [f"{COPY_OLD}self.session.add(old.scalar(1))\n        self.session.commit()\n"],
        [f"{COPY_OLD}db = self.session\n        db.scalar(old.scalar(1))\n"],
        [
            f"{COPY_OLD}self.save(old.scalar(1))\n",
            "def save(self, row):\n        self.keep(row)\n",
            "def keep(self, row):\n        self.session.scalar(row)\n",
        ],
        [
            f"{COPY_OLD}self.db.scalar(old.scalar(1))\n",
            "@property\n",
            "def db(self) -> Session:\n        return self.session\n",
        ],
        [
            f"{COPY_OLD}self.get().scalar(old.scalar(1))\n",
            "def get(self) -> Session:\n        return self.session\n",
        ],
        [f"{COPY_OLD}def save(row):\n            self.session.scalar(row)\n        save(old.scalar(1))\n"],
        [f"{COPY_OLD}old.flush()\n        keep(self)\n"],
    ],
)
def test_a_sync_session_next_to_the_one_of_the_object(tmp_path: Path, methods: list[str]) -> None:
    """The method, or something it calls, takes the async one out of the object: it needs one of each."""
    copy = "".join(f"    {method}" for method in methods)
    keep = "def keep(unit: Unit):\n    unit.session.flush()\n"
    a = source_analysis(tmp_path, f"{UNIT}{copy}{keep}{ROUTE}Unit(session).run()\n")
    assert "CV020" in codes(a)
    assert "`Session(eng)` is sync, and `self.session` is async" in a.entries[0].message
    # A context is one that a coroutine of kwik takes its session from.
    get = "def get(ctx: Context, old: Session):\n    old.flush()\n    return crud_users.get(entity_id=1, context=ctx)\n"
    a = source_analysis(tmp_path, f"{get}{ROUTE}get(ctx, Session(eng))\n")
    assert codes(a) == ["CV020"]


def test_classes_that_have_each_other(tmp_path: Path) -> None:
    """The session of one of them is found from the other."""
    source = f"{KNOWN}    def pair(self):\n        self.unit = Unit(self)\n"
    source += "class Unit:\n    def __init__(self, repo: Repo):\n        self.repo = repo\n"
    source += f"{ROUTE}use(made())\ndef copy(unit: Unit, old: Session):\n    unit.repo.session.commit()\n"
    a = source_analysis(tmp_path, f"{source}def use(unit: Unit):\n    copy(unit, Session(eng))\n")
    assert blocked(a) == [("unit.repo.session.commit()", "CV020")]
    assert "`unit.repo.session` is async" in a.entries[0].message
    # Each object is made with the other one.
    source = "class Repo:\n    def __init__(self):\n        self.unit = Unit(self, made())\n"
    source += "class Unit:\n    def __init__(self, repo: Repo, session: Session):\n        self.repo = repo\n"
    source += f"        self.session = session\n{ROUTE}use(made())\ndef copy(repo: Repo, old: Session):\n"
    source += "    repo.unit.session.commit()\ndef use(repo: Repo):\n    copy(repo, Session(eng))\n"
    assert blocked(source_analysis(tmp_path, source)) == [("repo.unit.session.commit()", "CV020")]


def test_a_closure_with_an_object_that_its_outer_function_gets(tmp_path: Path) -> None:
    """What the callers of the outer function give decides whether the session of the object is async."""
    source = "class Repo:\n    def __init__(self, session: Session):\n        self.session = session\n"
    source += "    def go(self):\n        self.session.flush()\n"
    source += "def outer(repo: Repo):\n    def inner():\n        repo.go()\n    return Depends(inner)\n"
    sync, own = "def script():\n    outer(Repo(Session(eng)))\n", f"{ROUTE}outer(Repo(session))\n"
    a = source_analysis(tmp_path, f"{source}{own}")
    assert (names(a), a.blocked) == ({"Repo.go", "outer.<locals>.inner"}, ())
    a = source_analysis(tmp_path, f"{source}{sync}")
    assert (names(a), a.blocked) == (set(), ())
    a = source_analysis(tmp_path, f"{source}{sync}{own}")
    assert (names(a), blocked(a)) == (set(), [("self.session.flush()", "CV020")])


CLIENT = "def client(app, session: Session):\n    {}def override() -> Session:\n{}    return override\n"
USES = "        session.scalar(1)\n        read(session)\n        {} session\n"


@pytest.mark.parametrize("keyword", ["", "async "])
@pytest.mark.parametrize("ending", ["return", "yield"])
def test_a_closure_with_the_session_of_a_sync_function(tmp_path: Path, keyword: str, ending: str) -> None:
    """Where the closure runs says nothing of what the callers of the function around it give."""
    source = f"{READ}{CLIENT.format(keyword, USES.format(ending))}"
    a = source_analysis(tmp_path, f"{source}def go(app):\n    x = Depends(client(app, Session(eng)))\n")
    assert (a.to_async, a.await_sites, a.retyped_functions, a.blocked) == (frozenset(), {}, {}, ())
    assert set(a.pinned) == {"app.m.client", "app.m.read"}
    # Of one with a session of either kind, no ``await`` is right.
    a = source_analysis(tmp_path, f"{source}{ROUTE}x = client(1, Session(eng)), Depends(client(1, session))\n")
    assert {"app.m.client", "app.m.read"} <= a.split_needed.keys()
    assert ("session.scalar(1)", "CV020") in blocked(a)
    assert "client.<locals>.override" not in retyped(a)


def test_a_closure_of_a_function_that_converted_code_calls(tmp_path: Path) -> None:
    """The code is on the async side also when no root is known to lead to it."""
    source = "def held(session: Session):\n    def inner():\n        return session.scalar(1)\n    return inner\n"
    source += "def go():\n    held(Session(eng))()\n"
    for body in (KWIK, "session.flush()"):
        used = f"def f(session: Session):\n    {body}\n    held(session)()\n"
        used += f"def g(session: Session):\n    {KWIK}\n    f(session)\n"
        a = source_analysis(tmp_path, f"{source}{used}")
        assert "f" in names(a)
        assert a.split_needed["app.m.held"][1] == "app.m.go"
        assert ("session.scalar(1)", "CV020") in blocked(a)
    assert source_analysis(tmp_path, f"{source}{used.replace(KWIK, '1')}").blocked == ()


def test_a_closure_that_only_an_overridden_method_leads_to(tmp_path: Path) -> None:
    """The method is converted with the one that overrides it, and what it calls is on both sides then."""
    source = (
        f"{READ}def held(session: Session):\n    def inner():\n        return read(session)\n    return inner()\n"
        "class Base:\n    def __init__(self, session: Session):\n        self.session = session\n"
        "    def run(self):\n        return held(self.session)\n"
        "    @property\n    def size(self):\n        return held(Session(eng))\n"
        "class Left(Base):\n    def run(self):\n        return self.session.scalar(2)\n"
    )
    a = source_analysis(tmp_path, f"{source}{ROUTE}return Left(session).run()\n")
    assert names(a) == {"Base.run", "Left.run", "route"}
    assert a.split_needed.keys() == {"app.m.read", "app.m.held", "app.m.held.<locals>.inner"}
    assert codes(a) == ["CV020"] * len(a.split_needed)


def test_a_closure_that_gives_its_session_to_an_untyped_function(tmp_path: Path) -> None:
    """That one has a sync session then, and an async one when both sides call the function around the closure."""
    source = (
        "def loose(db):\n    db.flush()\ndef client(session: Session):\n    def override():\n        loose(session)\n"
    )
    source += "    return Depends(override)\ndef go():\n    client(Session(eng))\n"
    assert source_analysis(tmp_path, source).blocked == ()
    assert blocked(source_analysis(tmp_path, f"{source}{ROUTE}client(session)\n")) == [("db.flush()", "CV022")]


def test_a_closure_with_a_session_that_is_sync_in_the_outer_function(tmp_path: Path) -> None:
    """The closure is a coroutine for another reason, and its own sessions are async all the same."""
    source = (
        "def outer(session: Session):\n    old = Session(eng)\n    def override(more: Session):\n"
        f"        {KWIK}\n        old.flush()\n        more.flush()\n        session.flush()\n"
        "    return Depends(override)\n"
    )
    a = source_analysis(tmp_path, source)
    assert awaited(a) == [KWIK, "more.flush()", "session.flush()"]


# -- containers ------------------------------------------------------------------------------------------------


@pytest.mark.parametrize(
    "body",
    [
        "for s in (session, other):\n        s.flush()",
        "for n, s in enumerate([session, other]):\n        s.flush()",
        "for s, t in zip([session], [other]):\n        s.flush()",
        "for _, s in {'a': session}.items():\n        s.flush()",
        "for s in list({'a': session}.values()):\n        s.flush()",
        "both = [session]\n    both.append(other)\n    for s in both:\n        s.flush()",
        "both = []\n    both.extend([session])\n    for s in both + [other]:\n        s.flush()",
        "both = {}\n    both['a'] = session\n    for s in both.values():\n        s.flush()",
        "[s.flush() for s in [session, *[other]] if s]",
        "for s in [x for x in (session, other)]:\n        s.flush()",
        "both = session, other\n    s = both[0]\n    s.flush()",
        "both = [session, other]\n    for s in both[1:]:\n        s.flush()",
        "s, t = session, Session(eng)\n    s.flush()\n    t.flush()",
        "t, *rest = [other, session]\n    s = rest[0]\n    s.flush()",
        "s = next(iter([session]))\n    s.flush()",
        "(s, n), t = (session, 1), Session(eng)\n    s.flush()\n    t.flush()",
        "match session:\n        case s:\n            s.flush()",
    ],
)
def test_a_session_in_a_container(tmp_path: Path, body: str) -> None:
    """An item is what was put in it."""
    a = source_analysis(tmp_path, f"@router.get('/')\ndef route(session: Session, other: Session):\n    {body}\n")
    assert (awaited(a), a.blocked) == (["s.flush()"], ())


@pytest.mark.parametrize("item", ["Session(eng)", "made()"])
def test_a_container_with_other_items_in_a_function_of_both_sides(tmp_path: Path, item: str) -> None:
    """The function needs a version for each side, although no ``await`` in it is certain."""
    source = f"def use(session: Session):\n    for s in (session, {item}):\n        s.flush()\n{ROUTE}use(session)\n"
    kept = "from app.m import use\ndef report(session):\n    use(session)\n"
    a = source_analysis(tmp_path, source, kept=kept)
    assert a.split_needed == {"app.m.use": ("app.m.route", "app.kept.report")}
    assert (blocked(a), codes(a)) == ([("s.flush()", "CV020")], ["CV020"])
    a = source_analysis(tmp_path, source.replace("use(session)\n", "session.info\n"), kept=kept)
    assert (a.split_needed, a.blocked) == ({}, ())


@pytest.mark.parametrize(
    ("body", "reason"),
    [
        ("for s in (session, Session(eng)):\n        s.flush()", "a sync one from one of its sources"),
        ("for s in (session, made()):\n        s.flush()", "which its sources do not settle"),
        ("for s in [session] if made() else made():\n        s.flush()", "which its sources do not settle"),
        ("*rest, s = (1, 2, session)\n    s.flush()", "which its sources do not settle"),
        ("both = [Session(eng)]\n    both.append(session)\n    both[0].flush()", "a sync one from one of its sources"),
    ],
)
def test_a_container_with_other_items_too(tmp_path: Path, body: str, reason: str) -> None:
    """What none of them is certain to be is reported once."""
    a = source_analysis(tmp_path, f"{ROUTE}{body}\n    session.flush()\n")
    assert awaited(a) == ["session.flush()"]
    assert codes(a) == ["CV022"]
    assert reason in a.entries[0].message


SESSIONS = (
    "from typing import Optional\ndef use(*args: Session, **more: Session):\n"
    "    args[0].flush()\n    more['a'].flush()\n"
    "def each(all: list[Session], pair: 'tuple[Session, int] | None', by: dict[str, Session]):\n"
    "    for s in all:\n        s.flush()\n    s, n = pair\n    s.flush()\n    by['a'].flush()\n"
    "def new() -> tuple[Session, int]:\n    return create_session(engine), 1\n"
    "def mixed() -> tuple[Session, Session]:\n    return create_session(engine), Session(eng)\n"
    "class Box:\n    def __init__(self, all: list[Session]):\n        self.all: list[Session] = all\n"
    "    def go(self):\n        for s in self.all:\n            s.flush()\n"
)


def test_the_annotations_of_containers(tmp_path: Path) -> None:
    """They change when all of the sessions in them are async, and say what the items are."""
    a = source_analysis(
        tmp_path,
        (
            f"{ENGINES}{SESSIONS}{ROUTE}use(session, a=session)\n    each([session], (session, 1), {{'a': session}})\n"
            "    s, n = new()\n    s.flush()\n    Box([session]).go()\n    t, u = mixed()\n"
            "    t.flush()\n    u.flush()\n"
        ),
    )
    assert names(a) == {"use", "each", "Box.go", "route"}
    assert a.blocked == ()
    assert "u.flush()" not in awaited(a)
    assert retyped(a) == {
        "use": ("args", "more"),
        "each": ("all", "by", "pair"),
        "new": ("return",),
        "Box.__init__": ("all",),
        "route": ("session",),
    }


@pytest.mark.parametrize("annotation", ["list[Session] | type[{}]", "list[Session] | Callable[[{}], None]"])
def test_an_annotation_that_names_a_class_for_something_else(tmp_path: Path, annotation: str) -> None:
    """What is a class or a function is no session: once the others are async, the annotation is right."""
    more = "from collections.abc import Callable\nfrom sqlalchemy.ext.asyncio import AsyncSession\n"
    used = f"def use(x: {annotation.format('Session')}):\n    for s in x:\n        s.flush()\n{ROUTE}use([session])\n"
    a = source_analysis(tmp_path / "one", more + used)
    assert (awaited(a), retyped(a)) == (["s.flush()", "use([session])"], {"use": ("x",), "route": ("session",)})
    changed = used.replace("list[Session]", "list[AsyncSession]").replace("session: Session", "session: AsyncSession")
    assert retyped(source_analysis(tmp_path / "two", more + changed)) == {}


PAIR = (
    "from collections.abc import Iterator\nfrom sqlalchemy import Connection\n"
    "class Box:\n    pair: tuple[Session, Engine]\n    def __init__(self, pair):\n        self.pair = pair\n"
    "    def go(self):\n        self.pair[0].flush()\n"
)


@pytest.mark.parametrize(
    ("annotation", "is_listed"),
    [
        ("tuple[Session, Engine]", False),
        ("tuple[Session, Connection]", False),
        ("'tuple[Session, int, Engine] | None'", False),
        ("tuple[Session, list[Engine]]", False),
        ("tuple[tuple[Session, Engine], int]", False),
        ("list[tuple[Session, Engine]]", False),
        ("dict[str, Session] | list[Engine]", False),
        ("dict[str, Session] | list[Session]", True),
        ("tuple[Session, list[Session]]", True),
        ("list[tuple[int, Session]]", True),
    ],
)
def test_the_annotation_of_a_container_with_something_else(tmp_path: Path, annotation: str, *, is_listed: bool) -> None:
    """It changes as a whole, so each object of one of the classes in it has to be async."""
    body = "    first = both[0]\n    first.flush()\n    session.flush()\n"
    source = f"{ENGINES}{PAIR}def use(both: {annotation}, session: Session):\n{body}{ROUTE}use(made(), session)\n"
    a = source_analysis(tmp_path, source)
    assert retyped(a)["use"] == (("both", "session") if is_listed else ("session",))


@pytest.mark.parametrize(
    ("engine", "is_listed"),
    [("engine", True), ("eng", False), ("made()", False), ("session.get_bind()", False)],
)
def test_the_annotation_of_a_session_with_its_engine(tmp_path: Path, engine: str, *, is_listed: bool) -> None:
    """What a function gives says of each what it is."""
    body = "session = create_session(engine)\n   "
    returned = f"def new() -> tuple[Session, Engine]:\n    {body} return session, {engine}\n"
    yielded = f"def one() -> Iterator[tuple[Session, Engine]]:\n    {body} yield session, {engine}\n"
    used = f"{ROUTE}s, e = new()\n    s.flush()\n    Box((session, {engine})).go()\n"
    used += "@router.get('/two')\ndef two(both=Depends(one)):\n    both[0].flush()\n"
    a = source_analysis(tmp_path, f"{ENGINES}{PAIR}{returned}{yielded}{USED}{used}")
    assert {name for name, found in retyped(a).items() if "return" in found} == ({"new", "one"} if is_listed else set())
    # That of the attribute is all that says what other objects of the class have.
    assert a.retyped_attributes == {}


# -- functions that are passed on ------------------------------------------------------------------------------


LOOSE = "import threading\nfrom fastapi import BackgroundTasks\ndef loose(db, n=0):\n    return db.scalar(1)\n"
WITH_TASKS = "@router.get('/')\ndef route(session: Session, tasks: BackgroundTasks, pool, loop):\n    "


@pytest.mark.parametrize(
    ("use", "code"),
    [
        ("list(map({}, [{}]))", "CV030"),
        ("list(filter({}, [{}]))", "CV030"),
        ("sorted([{1}], key={0})", "CV030"),
        ("[{1}].sort(key={0})", "CV030"),
        ("functools.reduce({}, [{}])", "CV030"),
        ("list(itertools.starmap({}, [({},)]))", "CV030"),
        ("pool.submit({}, {})", "CV030"),
        ("pool.submit({}, db={})", "CV030"),
        ("loop.run_in_executor(None, {}, {})", "CV030"),
        ("loop.run_in_executor(None, partial({}, {}))", "CV030"),
        ("threading.Thread(target={}, args=({},)).start()", "CV030"),
        ("threading.Thread(target={}, kwargs={{'db': {}}}).start()", "CV030"),
        ("threading.Timer(1, {}, [{}]).start()", "CV030"),
        ("run = partial({}, {})", "CV022"),
        ("run = partial(partial({}, db={}))", "CV022"),
        ("tasks.add_task({}, {})", "CV022"),
        ("tasks.add_task(partial({}, {}))", "CV022"),
        ("pool.submit(partial({}, n=1), {})", "CV030"),
        ("pool.map({}, [{}])", "CV022"),
    ],
)
def test_an_untyped_function_that_is_passed_on_with_a_session(tmp_path: Path, use: str, code: str) -> None:
    """What calls it gives it the session, so what it does there is no less a coroutine than after a call."""
    source = f"import itertools\n{LOOSE}{WITH_TASKS}"
    a = source_analysis(tmp_path, f"{source}{use.format('loose', 'session')}\n")
    assert blocked(a) == [("db.scalar(1)", code)]
    assert codes(a) == ["CV022"] * (code == "CV022")
    # With a sync one, there is nothing to say.
    a = source_analysis(tmp_path, f"{source}{use.format('loose', 'Session(eng)')}\n    session.flush()\n")
    assert a.blocked == ()


COMMITTING = (
    "def committing(fn):\n    def wrapper(session: Session):\n        found = fn(session)\n        session.commit()\n"
    "        return found\n    return wrapper\n"
)
GIVING_BACK = "def back(fn):\n    def wrapper(*args):\n        return fn(*args)\n    return wrapper\n"


@pytest.mark.parametrize(
    ("decorator", "names_"),
    [
        (f"{COMMITTING}@committing\n", ["session.commit()", "session.scalar(1)"]),
        (f"{GIVING_BACK}@back\n", ["session.scalar(1)"]),
        ("@wrap\n", ["session.scalar(1)"]),
        ("", ["session.scalar(1)"]),
    ],
)
def test_a_decorated_function_that_is_given_to_map(tmp_path: Path, decorator: str, names_: list[str]) -> None:
    """What it does with the session is no coroutine that anything awaits, and neither is what its wrapper does."""
    a = source_analysis(tmp_path, f"{decorator}{READ}{ROUTE}return sum(map(read, [session]))\n")
    assert blocked(a) == [(name, "CV030") for name in names_]
    assert (names(a), codes(a)) == (set(), [])


@pytest.mark.parametrize(
    ("source", "use"),
    [
        ("def go(x):\n    x.commit()\n", "for s in (session, Session(eng)):\n        go(s)"),
        ("def go(x):\n    x.commit()\n", "go(session if made() else Session(eng))"),
        ("def go(all):\n    for x in all:\n        x.commit()\n", "go([session, Session(eng)])"),
        ("def go(all):\n    x = all['a']\n    x.commit()\n", "go({'a': session, 'b': Session(eng)})"),
        # The method of the dictionary has the name of one of a session.
        ("def go(all):\n    x = all.get('a')\n    x.commit()\n", "go({'a': session, 'b': Session(eng)})"),
        ("def go(**all):\n    x = all['a']\n    x.commit()\n", "go(a=session, b=Session(eng))"),
        ("def go(x=None):\n    x = x or Session(eng)\n    x.commit()\n", "go(session)"),
        ("def go(x):\n    x.commit()\n", "for s in (session, Session(eng)):\n        go(s)\n    go(session)"),
        ("def go(y):\n    then(y)\ndef then(x):\n    x.commit()\n", "go(session or Session(eng))"),
    ],
)
def test_an_untyped_function_that_gets_an_object_of_either_kind(tmp_path: Path, source: str, use: str) -> None:
    """No ``await`` is right for both, and a type would not make it so: the finding says what the object is."""
    a = source_analysis(tmp_path, f"{source}{ROUTE}{use}\n")
    assert blocked(a) == [("x.commit()", "CV022")]
    [entry] = a.entries
    assert "a sync one from one of its sources, and an async one from another" in entry.message
    assert "keep the code of the sync one apart" in (entry.fix or "")


def test_an_untyped_function_that_enters_an_object_of_either_kind(tmp_path: Path) -> None:
    """The ``with`` and what it gives have one finding."""
    source = f"def go(x):\n    with x as s:\n        s.commit()\n{ROUTE}go(session if made() else Session(eng))\n"
    a = source_analysis(tmp_path, source)
    assert (blocked(a), codes(a)) == ([("x", "CV022"), ("s.commit()", "CV022")], ["CV022"])


def test_an_untyped_function_that_gets_an_object_that_stays_sync(tmp_path: Path) -> None:
    """Of an engine that is not rewritten, neither one is async."""
    source = "def go(x):\n    x.connect()\nengine = create_engine(1)\n"
    a = source_analysis(tmp_path, f"{source}{ROUTE}go(engine if made() else eng)\n")
    assert (a.blocked, a.entries) == ((), ())


MAKERS = (
    "from collections.abc import Callable\nfrom fastapi import Request\nfrom sqlalchemy.orm import sessionmaker\n"
    "engine = create_engine(1)\nLocal = create_session_factory(engine)\nold = sessionmaker(eng)\n"
)
COUNT = "def count({}):\n    s = make()\n    s.scalar(1)\n    s.close()\n"
OPENED = "def count(make):\n    with make() as s:\n        s.scalar(1)\n"
OUTER = "def outer(make):\n    count(make)\n"
LATE = "def late(s):\n    s.scalar(1)\n    s.close()\ndef count({}):\n    s = make()\n    late(s)\n"
USES_OF_MADE = [("s.scalar(1)", "CV022"), ("s.close()", "CV022")]


@pytest.mark.parametrize("factory", ["request.app.state.SessionLocal", "Local"])
@pytest.mark.parametrize(
    ("source", "use", "left"),
    [
        (COUNT.format("make"), "count({})", USES_OF_MADE),
        (OPENED, "count({})", [("make()", "CV022"), ("s.scalar(1)", "CV022")]),
        (COUNT.format("make"), "await asyncio.to_thread(count, {})", USES_OF_MADE),
        (f"{COUNT.format('make')}{OUTER}", "outer({})", USES_OF_MADE),
        (LATE.format("make"), "count({})", USES_OF_MADE),
        (LATE.format("make: sessionmaker"), "count({})", USES_OF_MADE),
    ],
)
def test_an_untyped_function_that_gets_a_session_factory(
    tmp_path: Path, factory: str, source: str, use: str, left: list[tuple[str, str]]
) -> None:
    """What it makes is async when the factory is: the call itself is no factory of kwik that would be rewritten."""
    start = f"{MAKERS}{source}@router.get('/')\nasync def route(request: Request):\n    await Local().flush()\n"
    a = source_analysis(tmp_path, f"{start}    {use.format(factory)}\n")
    assert (blocked(a), codes(a)) == (left, ["CV022"])
    # Of one that stays sync there is nothing to say.
    assert source_analysis(tmp_path, f"{start}    {use.format('old')}\n").blocked == ()


@pytest.mark.parametrize(
    ("source", "use"),
    [
        (COUNT.format("make"), "count(Local) + count(old)"),
        (COUNT.format("make"), "count(old)\n    count(request.app.state.SessionLocal)"),
        (f"{COUNT.format('make')}{OUTER}", "outer(old)\n    outer(Local)"),
        ("def count(s):\n    s.scalar(1)\n    s.close()\n", "count(Local()) + count(old())"),
        ("def count(s):\n    s.scalar(1)\n    s.close()\n", "count(Session(eng))\n    count(Local())"),
    ],
)
def test_an_untyped_function_that_gets_one_of_each_kind(tmp_path: Path, source: str, use: str) -> None:
    """The class of neither is right for it: its finding is that of an object of either kind."""
    start = f"{MAKERS}{source}@router.get('/')\nasync def route(request: Request):\n    await Local().flush()\n"
    a = source_analysis(tmp_path, f"{start}    {use}\n")
    assert (blocked(a), codes(a)) == (USES_OF_MADE, ["CV022"])
    assert "a sync one from one of its sources, and an async one from another" in a.entries[0].message
    assert "keep the code of the sync one apart" in (a.entries[0].fix or "")


def test_an_untyped_function_that_gets_a_session_factory_and_is_converted(tmp_path: Path) -> None:
    """The session would be closed in vain."""
    source = f"{MAKERS}{COUNT.format('make')}    {KWIK}\n@router.get('/')\ndef route(request: Request):\n"
    a = source_analysis(tmp_path, f"{source}    count(request.app.state.SessionLocal)\n")
    assert (names(a), blocked(a)) == ({"count", "route"}, USES_OF_MADE)


def test_a_session_that_is_made_where_nothing_awaits(tmp_path: Path) -> None:
    """The session is an async one there too: what another function does with it has the finding, and not the call."""
    source = f"{MAKERS}def late(s):\n    s.close()\nclass K:\n    def __init__(self):\n        self.s = Local()\n"
    a = source_analysis(tmp_path, f"{source}        late(self.s)\n{ROUTE}Local().flush()\n    K()\n")
    assert blocked(a) == [("s.close()", "CV022")]


@pytest.mark.parametrize("use", ["{}, 1", "partial({}, 1)", "{}, args=(1,)"])
def test_a_function_that_is_passed_on_with_something_else(tmp_path: Path, use: str) -> None:
    """Only the arguments that it is given count."""
    source = f"{LOOSE}{WITH_TASKS}pool.submit({use.format('loose')})\n    made(session)\n"
    assert source_analysis(tmp_path, source).blocked == ()


def test_a_function_that_is_passed_on_with_a_sync_session(tmp_path: Path) -> None:
    """It is on the sync side as one that is called with it, unless something gives it an async one as well."""
    source = f"{READ}{LOOSE}{WITH_TASKS}"
    a = source_analysis(tmp_path, f"{source}session.flush()\n    tasks.add_task(read, Session(eng))\n")
    assert (names(a), a.pinned, a.blocked) == ({"route"}, {"app.m.read": "app.m.route"}, ())
    a = source_analysis(tmp_path, f"{source}session.flush()\n    pool.submit(read, Session(eng))\n")
    assert (names(a), a.pinned, a.blocked) == ({"route"}, {"app.m.read": "app.m.route"}, ())
    a = source_analysis(tmp_path, f"{source}tasks.add_task(read, Session(eng))\n    tasks.add_task(read, session)\n")
    assert "app.m.read" in a.split_needed
    assert blocked(a) == [("session.scalar(1)", "CV020")]
    a = source_analysis(tmp_path, f"{COPY}{LOOSE}{WITH_TASKS}tasks.add_task(copy, Session(eng), session)\n")
    assert "from one call in `app.m.route`: `Session(eng)` is sync, and `session` is async" in a.entries[0].message


@pytest.mark.parametrize(
    ("annotation", "sites", "left"),
    [
        ("tuple[int, Session]", ["both[1].flush()"], []),
        ("tuple[Session, ...]", ["both[0].flush()", "both[1].flush()"], []),
        ("tuple[int, Session] | list[Session]", [], [("both[0].flush()", "CV022"), ("both[1].flush()", "CV022")]),
        ("Callable[[Session], int]", [], []),
        ("made[Session]", [], []),
    ],
)
def test_the_items_that_an_annotation_gives(
    tmp_path: Path, annotation: str, sites: list[str], left: list[tuple[str, str]]
) -> None:
    """Each item of a tuple has its own type, unless the annotation leaves that open."""
    body = "both[0].flush()\n    both[1].flush()"
    source = f"from typing import Callable\ndef use(both: {annotation}):\n    {body}\n{ROUTE}session.flush()\n"
    a = source_analysis(tmp_path, f"{source}    use(made())\n")
    assert awaited(a) == [*sites, "session.flush()", *(["use(made())"] if sites else [])]
    assert blocked(a) == left
    assert ("use" in retyped(a)) == bool(sites)


@pytest.mark.parametrize(
    ("alias", "annotation"),
    [
        ("Tree = list['Tree | int']", "Tree"),
        ("Tree = dict[str, 'Tree'] | list['Tree'] | str | None", "Tree"),
        ("type Tree = dict[str, Tree] | list[Tree] | str", "list[Tree]"),
        ("Tree = list['Other']\nOther = dict[str, 'Tree']", "Other"),
        ("Tree = list['Tree | Session']", "Tree"),
        ("Tree = tuple['Tree', Session]", "Tree"),
        ("Tree = dict[str, 'Tree | list[Session]']", "Tree"),
    ],
)
def test_an_annotation_that_is_made_of_itself(tmp_path: Path, alias: str, annotation: str) -> None:
    """It ends, whether or not a session is in it."""
    source = f"{alias}\ndef walk(tree: {annotation}) -> {annotation}:\n    for part in tree:\n        walk(part)\n"
    a = source_analysis(tmp_path, f"{source}    return tree\n{ROUTE}session.flush()\n    walk([session])\n")
    assert names(a) == {"route"}


# -- transactions and connections ------------------------------------------------------------------------------


@pytest.mark.parametrize(
    ("body", "sites"),
    [
        ("with session.begin_nested() as nested:\n        nested.rollback()", ["nested.rollback()"]),
        ("with session.begin() as tx:\n        tx.commit()", ["tx.commit()"]),
        ("tx = session.begin_nested()\n    tx.rollback()", ["session.begin_nested()", "tx.rollback()"]),
        ("with session.begin_nested() as nested:\n        nested.is_active", []),
        ("session.begin_nested()\n    session.rollback()", ["session.begin_nested()", "session.rollback()"]),
        ("session.flush()\n    return session.begin()", ["session.flush()"]),
        # One that is entered later is started there.
        ("tx = session.begin()\n    with tx:\n        tx.commit()", ["tx.commit()"]),
        (
            "with create_engine(1).begin() as c, c.begin_nested() as tx:\n        tx.close()\n        c.execute(1)",
            ["tx.close()", "c.execute(1)"],
        ),
    ],
)
def test_the_transactions_of_an_async_session(tmp_path: Path, body: str, sites: list[str]) -> None:
    """Their methods are coroutines, and one that is not entered begins when it is awaited; who gets one decides."""
    a = source_analysis(tmp_path, f"{ROUTE}{body}\n")
    assert (awaited(a), a.blocked) == (sites, ())


def test_a_method_that_an_async_transaction_lacks(tmp_path: Path) -> None:
    """The one of a session cannot be closed: a later rule reports the methods that are not known."""
    a = source_analysis(tmp_path, f"{ROUTE}tx = session.begin()\n    tx.close()\n")
    assert awaited(a) == ["session.begin()"]
    found = resolve_in(a.facts.symbols, "app.m.route", "tx.close()")
    assert isinstance(found, Resolved)
    assert (found.kind, found.owner) == ("session_unknown", "AsyncSessionTransaction")


@pytest.mark.parametrize(
    ("body", "place", "fix"),
    [
        (
            "with session.connection() as c:",
            "session.connection()",
            "`c = await session.connection()`, without a `with`",
        ),
        ("with session.connection():", "session.connection()", "`await session.connection()`, without a `with`"),
        ("conn = session.connection()\n    with conn as c:", "conn", "`c = conn`, without a `with`"),
        (
            "conn = session.connection()\n    with conn.execution_options(a=1) as c:",
            "conn.execution_options(a=1)",
            "`c = await conn.execution_options(a=1)`, without a `with`",
        ),
        (
            "with session.connection().execution_options(a=1) as c:",
            "session.connection().execution_options(a=1)",
            "`c = await (await session.connection()).execution_options(a=1)`, without a `with`",
        ),
    ],
)
def test_a_connection_that_is_started_already(tmp_path: Path, body: str, place: str, fix: str) -> None:
    """``async with`` cannot start it again, so the ``with`` is one finding, and its connection an async one."""
    use = "c.execute(1)" if " as c:" in body else "session.flush()"
    a = source_analysis(tmp_path, f"{ENGINES}{ROUTE}{body}\n        {use}\n")
    before = [] if place == "session.connection()" else ["session.connection()"]
    assert awaited(a) == [*before, use]
    assert a.enter_sites == {}
    assert blocked(a) == [(place, "CV022")]
    [entry] = a.entries
    assert "started already" in entry.message
    assert fix in (entry.fix or "")


def test_a_started_connection_that_is_awaited_already(tmp_path: Path) -> None:
    """``async with`` is no better around the ``await``."""
    source = "async def f(session: Session):\n    with (await session.connection()) as c:\n        await c.execute(1)\n"
    a = source_analysis(tmp_path, source)
    assert (a.await_sites, a.enter_sites) == ({}, {})
    assert "`c = await session.connection()`, without a `with`" in (a.entries[0].fix or "")
    for name in ("conn", "other"):
        used = f"conn = await session.connection()\n    other = made()\n    with {name} as c:"
        a = source_analysis(tmp_path, source.replace("with (await session.connection()) as c:", used))
        assert codes(a) == ["CV022"] * (name == "conn")


def test_a_connection_with_options_that_is_not_started(tmp_path: Path) -> None:
    """
    Those of the engine are set before there is a connection, and a sync engine stays as it is.

    A connection that gets them where it is opened is no finding: the engine can have them instead.
    """
    a = source_analysis(
        tmp_path,
        (
            f"{ENGINES}{ROUTE}with engine.execution_options(a=1).connect() as c:\n        c.execute(1)\n"
            "    with eng.connect().execution_options(a=1) as d:\n        d.execute(1)\n"
        ),
    )
    assert (awaited(a), a.blocked) == (["c.execute(1)"], ())
    a = source_analysis(
        tmp_path, f"{ENGINES}{ROUTE}with engine.connect().execution_options(a=1) as c:\n        c.execute(1)\n"
    )
    assert (awaited(a), a.blocked) == (["c.execute(1)"], ())


# -- what needs a sync engine ----------------------------------------------------------------------------------


@pytest.mark.parametrize(
    ("source", "left"),
    [
        ("async def f(e: Engine = Depends(new)):\n    Session(e)\n", ["Session(e)"]),
        ("async def f(e: AsyncEngine = Depends(new)):\n    Session(e)\n", ["Session(e)"]),
        ("async def f(e=Depends(new)):\n    sqlalchemy.MetaData().create_all(e)\n", ["MetaData().create_all(e)"]),
        (
            "async def f():\n    Session(engine)\n    sessionmaker(engine)\n",
            ["Session(engine)", "sessionmaker(engine)"],
        ),
        ("async def f():\n    e = create_async_engine('x')\n    Session(e)\n", ["Session(e)"]),
        (
            "async def f():\n    async with create_async_engine('x').begin() as c:\n        Session(c)\n",
            ["Session(c)"],
        ),
        ("mk = sessionmaker()\nmk.configure(bind=engine)\n", ["mk.configure(bind=engine)"]),
        ("mk = create_session_factory()\nmk.configure(bind=engine)\n", []),
        ("async def f():\n    return lambda: Session(bind=engine)\n", ["Session(bind=engine)"]),
        ("def f():\n    return list(Session(engine) for _ in 'ab')\n", ["Session(engine)"]),
        ("class K:\n    def __init__(self):\n        self.session = Session(engine)\n", ["Session(engine)"]),
    ],
)
def test_a_sync_object_made_in_code_that_is_async_already(tmp_path: Path, source: str, left: list[str]) -> None:
    """The engine is at fault that becomes async or that an earlier run made so, whatever is around the call."""
    a = source_analysis(tmp_path, f"{ENGINES}def new():\n    return engine\n{USED}{source}")
    assert [(text.removeprefix("sqlalchemy."), code) for text, code in blocked(a)] == [(text, "CV030") for text in left]
    assert all("it needs a sync engine" in item.reason for item in a.blocked)


@pytest.mark.parametrize(
    ("source", "calls", "expected"),
    [
        (
            "def opened(e: Engine) -> Session:\n    return create_session(e)\n",
            "opened(engine).flush()",
            {"opened": ("e", "return")},
        ),
        (
            "def opened(e: Engine):\n    e.dispose()\n    return create_session(bind=e)\n",
            "opened(engine).flush()",
            {"opened": ("e",)},
        ),
        (
            "def opened(e: Engine):\n    def new():\n        return create_session(e)\n    return new()\n",
            "opened(engine).flush()",
            {"opened": ("e",)},
        ),
        # What gives several, or one in a container, makes them as well.
        *(
            (f"def opened(e: Engine){returns}:\n    return {made}\n", f"{use}.flush()", {"opened": ("e", *names)})
            for returns, made, use, names in (
                (" -> list[Session]", "[create_session(e)]", "opened(engine)[0]", ["return"]),
                ("", "[create_session(e) for _ in 'ab']", "opened(engine)[0]", []),
                (" -> dict[str, Session]", "{'a': create_session(e)}", "opened(engine)['a']", ["return"]),
                (" -> 'tuple[Session]'", "(create_session(e),)", "opened(engine)[0]", ["return"]),
                ("", "[[create_session(e)]]", "opened(engine)[0][0]", []),
            )
        ),
        # Nothing here says that the engine is async, or a sync one is given too.
        ("def opened(e: Engine):\n    return e\n", "opened(engine)", {}),
        ("def opened(e: Engine):\n    e = made(e)\n    return create_session(e)\n", "opened(engine)", {}),
        ("def opened(e: Engine) -> Session:\n    return create_session(e)\n", "opened(eng).flush()", {}),
        ("def opened(e: Engine):\n    return Session(e)\n", "opened(eng).flush()", {}),
    ],
)
def test_an_engine_that_a_rewritten_factory_gets(
    tmp_path: Path, source: str, calls: str, expected: dict[str, tuple[str, ...]]
) -> None:
    """The callers give an async one by then, so its annotation changes and its methods are awaited."""
    a = source_analysis(tmp_path, f"{ENGINES}{source}{ROUTE}create_session(engine).flush()\n    {calls}\n")
    assert {name: found for name, found in retyped(a).items() if name != "route"} == expected
    assert ("e.dispose()" in awaited(a)) == ("dispose" in source)
    assert not any("dispose" in text for text, _ in blocked(a))


def test_an_engine_that_an_async_factory_gets_already(tmp_path: Path) -> None:
    """That says nothing of what becomes async, so what the function does with the engine is reported."""
    source = "from kwik.database import create_async_session\ndef opened(e: Engine):\n    e.dispose()\n"
    a = source_analysis(tmp_path, f"{ENGINES}{source}    return create_async_session(e)\n{USED}    opened(engine)\n")
    assert blocked(a) == [("e.dispose()", "CV022")]


# -- the attributes of classes ---------------------------------------------------------------------------------


@pytest.mark.parametrize(
    ("source", "expected"),
    [
        # A method that only the sync side uses says nothing of the session.
        (
            (
                "class Box(BaseModel):\n    session: Session\n    @property\n    def size(self):\n        return 1\n"
                "class Own(Hook):\n    def check(self, box: Box):\n        return box.size\n"
                f"{ROUTE}Box(session=session).session.flush()\n"
            ),
            {"app.m.Box": ("session",)},
        ),
        (
            (
                "class Box(BaseModel):\n    session: Session\n    old: Session\n"
                f"{ROUTE}Box(session=session, old=Session(eng)).session.flush()\n"
            ),
            {"app.m.Box": ("session",)},
        ),
        (
            (
                "class Box:\n    session: Session\nclass More(Box): ...\n"
                f"{ROUTE}Box(session=session).session.flush()\n    More(session=Session(eng))\n"
            ),
            {},
        ),
        (
            (
                "class Box:\n    session: Session\nclass Own(Hook):\n"
                "    def check(self, session: Session):\n        return Box(session=session)\n"
                f"{ROUTE}Box(session=session).session.flush()\n"
            ),
            {},
        ),
        (
            (
                "from dataclasses import dataclass\n@dataclass\nclass Box:\n"
                "    n: int\n    session: Session\n    old: Session\n"
                f"{ROUTE}Box(1, session, Session(eng)).session.flush()\n"
            ),
            {"app.m.Box": ("session",)},
        ),
        (
            (
                "from dataclasses import dataclass\n@dataclass(frozen=True)\nclass Box:\n"
                "    session: Session\n    old: Session\n"
                f"{ROUTE}Box(session, Session(eng)).session.flush()\n"
            ),
            {"app.m.Box": ("session",)},
        ),
        # With this option, the places are not those of the fields.
        (
            (
                "from dataclasses import dataclass\n@dataclass(kw_only=True)\nclass Box:\n"
                "    session: Session\n    old: Session\n"
                f"{ROUTE}Box(session, Session(eng))\n    session.flush()\n"
            ),
            {},
        ),
        # The constructor of such a class is not known, so either of them may get the sync one.
        (
            (
                "@made()\nclass Box:\n    old: Session\n    session: Session\n"
                f"{ROUTE}Box(session, Session(eng))\n    session.flush()\n"
            ),
            {},
        ),
        (
            f"@made()\nclass Box:\n    n: int\n    session: Session\n{ROUTE}Box(1, session)\n    session.flush()\n",
            {"app.m.Box": ("session",)},
        ),
        (
            (
                "class Box(BaseModel):\n    all: list[Session]\n    n: int\n"
                f"{ROUTE}for s in Box(all=[session], n=1).all:\n        s.flush()\n"
            ),
            {"app.m.Box": ("all",)},
        ),
    ],
)
def test_the_attributes_that_change(tmp_path: Path, source: str, expected: dict[str, tuple[str, ...]]) -> None:
    """Those that hold an async session in every object of the class."""
    a = source_analysis(tmp_path, source)
    assert a.retyped_attributes == expected
    assert a.blocked == ()


STARTED_ELSEWHERE = [
    # ``await`` or ``async with`` gets one of several, or gives it a name
    ("t = await session.begin()\n    await (t.commit() if session else t.rollback())", 0),
    ("await (session and session.commit())", 0),
    ("c = session.commit()\n    d = session.rollback()\n    await (c if session else d)", 0),
    ("c = session.scalar(1)\n    await (c or made())", 0),
    ("c = session.scalar(1)\n    await (session and c)", 0),
    ("c = session.scalar(1)\n    await (d := c)", 0),
    ("c = session.scalar(1)\n    await ((made() if session else c) or (d := made()))", 0),
    ("c = session.scalar(1)\n    await (made(1) if c else made())", 1),  # which is no value of it
    # nor is the left part of ``and``, which counts as true or is what 1.x awaited in vain
    ("c = session.scalar(1)\n    await (c and made(c))", 1),
    ("c = session.scalar(1)\n    d = session.scalar(2)\n    await (c and d and made())", 2),
    ("await (session.scalar(1) and made())", 1),
    ("await ((session.scalar(1) and session.commit()) or made())", 1),
    ("async with (t := session.begin()):\n        await t.rollback()", 0),
    ("async with (c := engine.connect()):\n        await c.scalar(1)", 0),
    # what the code of an async session keeps may be started in another place; what it drops cannot be
    ("t = session.begin()\n    await t.start()", 0),
    ("t = session.begin()\n    await made(t)", 0),
    ("own: AsyncSession = x\n    t = own.begin()\n    await made(t)", 0),
    ("session.begin_nested()", 1),
    # what this one gives cannot be awaited
    ("t = engine.begin()\n    async with t as c:\n        await c.scalar(1)", 0),
    ("t = engine.begin()\n    made(t)", 0),
]


@pytest.mark.parametrize(("body", "count"), STARTED_ELSEWHERE)
def test_a_transaction_that_is_started_elsewhere(tmp_path: Path, body: str, count: int) -> None:
    """Code of 2.0 gets no second ``await`` for what it awaits or enters in another way than at once."""
    header = "from sqlalchemy.ext.asyncio import AsyncEngine, AsyncSession\n"
    a = source_analysis(tmp_path, f"{header}async def f(session: AsyncSession, engine: AsyncEngine, x):\n    {body}\n")
    assert (len(a.await_sites), a.enter_sites, a.entries) == (count, {}, ())


@pytest.mark.parametrize("with_", ["with (t := session.begin()):", "with (t := session.begin()), lock:"])
def test_a_transaction_that_with_enters_and_names(tmp_path: Path, with_: str) -> None:
    """An ``await`` would give what no plain ``with`` enters: the transaction is left as it is."""
    a = source_analysis(tmp_path, f"{ROUTE}session.flush()\n    {with_}\n        t.rollback()\n")
    assert awaited(a) == ["session.flush()", "t.rollback()"]


def test_a_transaction_of_the_session_of_kwik(tmp_path: Path) -> None:
    """The dependency of kwik has the same name in both versions, and gives a sync session in 1.x."""
    body = "t = db.begin()\n    t.rollback()\n"
    header = "from kwik.dependencies import Session as Db\n"
    for word in ("", "async "):
        a = source_analysis(tmp_path, f"{header}@router.get('/')\n{word}def f(db: Db):\n    {body}")
        assert awaited(a) == ["db.begin()", "t.rollback()"]
