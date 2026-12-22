"""
The entries for calls that nothing awaits, against what happens: each module is converted and then run.

Python tells where a coroutine was made that nothing awaited: there, and nowhere else, an entry has to stand. It is
still there when the converted module, which nobody has corrected, is converted once more.
"""

import asyncio
import enum
import gc
import inspect
import re
import sys
import warnings
from collections.abc import Callable, Iterator
from contextlib import asynccontextmanager, contextmanager
from functools import partial
from pathlib import Path
from typing import Any

import pydantic
import pytest
from kwik_migrate.convert.config import Config
from kwik_migrate.convert.manifest import Manifest
from kwik_migrate.convert.pipeline import convert
from kwik_migrate.report import Entry
from sqlalchemy import ForeignKey, orm

from .conftest import write_files
from .snippets import HEADER, KWIK, ROUTE
from .test_analysis_random import Router, Users

REPO = f"class Repo:\n    def load(self, key):\n        return {KWIK}\n"
MEMORY = "class Memory:\n    def load(self, key): ...\n"
RELATED = (
    "from sqlalchemy import ForeignKey\n"
    "from sqlalchemy.orm import DeclarativeBase, Mapped, mapped_column, relationship\n"
    "class Base(DeclarativeBase): ...\n"
    "class Repo(Base):\n    __tablename__ = 'repo'\n    id: Mapped[int] = mapped_column(primary_key=True)\n"
    f"    book_id = mapped_column(ForeignKey('book.id'))\n    def load(self, key):\n        return {KWIK}\n"
    "class Book(Base):\n    __tablename__ = 'book'\n    id: Mapped[int] = mapped_column(primary_key=True)\n"
    "    repo = relationship('Repo', uselist=False, viewonly=True)\n    repos = relationship('Repo')\n"
)
"""Two models of SQLAlchemy, the first of which has a method that is converted."""
CONVERTED_REPO = f"class Repo:\n    async def load(self, key):\n        return await {KWIK}\n"
"""The same class after the conversion."""
FRAMES = 20


class Database:
    """A session after the conversion: each of its methods is a coroutine."""

    def __getattr__(self, name: str) -> Callable[..., object]:
        """Return the method."""

        async def method(*_: object, **__: object) -> int:
            return 1

        return method


class Inline:
    """Calls what a thread would call, in the place where it is given, so that the line is known."""

    run = staticmethod(asyncio.run)
    gather = staticmethod(asyncio.gather)

    @staticmethod
    async def to_thread(function: Callable[..., object], *args: object) -> object:
        """Return what a call of the function gives."""
        return function(*args)

    @staticmethod
    def submit(function: Callable[..., object], *args: object, **kwargs: object) -> object:
        """Return what a call of the function gives."""
        return function(*args, **kwargs)


class Request:
    """A request with a session in its state."""

    def __init__(self) -> None:
        """Make one."""
        self.state = type("State", (), {"db": Database()})()


@pytest.fixture(autouse=True)
def _origins() -> Iterator[None]:
    before = sys.get_coroutine_origin_tracking_depth()
    sys.set_coroutine_origin_tracking_depth(FRAMES)
    yield
    sys.set_coroutine_origin_tracking_depth(before)


def _without_imports(source: str) -> str:
    """Return a module with empty lines in the place of its imports, so that the others keep their numbers."""
    imports = r"^(?:from \S+ )?import (?:\([^)]*\)|[^\n(]*)$"
    return re.sub(imports, lambda found: "\n" * found[0].count("\n"), source, flags=re.MULTILINE)


def _run(code: str, start: str) -> list[int]:
    """Run ``start`` in a converted module and return the lines that made a coroutine which nothing awaited."""
    given = {"asyncio": Inline, "crud_users": Users(), "Database": Database, "Request": Request, "partial": partial}
    given |= {"contextmanager": contextmanager, "Depends": lambda item: item, "APIRouter": Router, "__name__": "app.m"}
    given |= {"BaseModel": pydantic.BaseModel, "Field": pydantic.Field, "Context": object, "Any": Any, "enum": enum}
    given |= {"made": lambda item: item, "asynccontextmanager": asynccontextmanager, "ForeignKey": ForeignKey}
    given |= {name: getattr(orm, name) for name in ("DeclarativeBase", "Mapped", "mapped_column", "relationship")}
    given |= dict.fromkeys(("Session", "AsyncSession", "session_scope", "async_session_scope", "eng"))
    source = _without_imports(code).replace("eng = sqlalchemy.create_engine('x')", "")
    with warnings.catch_warnings(record=True) as unawaited:
        warnings.simplefilter("always")
        exec(compile(source, "app.m", "exec"), given)  # noqa: S102

        async def main() -> None:
            result = eval(start, given)  # noqa: S307
            if inspect.isawaitable(result):
                await result

        asyncio.run(main())
        gc.collect()
    messages = [str(warning.message) for warning in unawaited]
    assert all("was never awaited" in message for message in messages), messages
    places = [re.findall(r'File "app\.m", line (\d+)', message) for message in messages]
    return sorted(int(found[-1]) if found else 0 for found in places)


def _convert(root: Path, source: str) -> tuple[str, list[Entry]]:
    """Convert a project with one module, and return its new source and the entries."""
    write_files(root, {"pyproject.toml": "", "src/app/m.py": source})
    config = Config.load(root)
    result = convert(root, config, Manifest.load(overlays=config.manifest_overlays))
    [code] = result.sources.values() or [source]
    return code, result.entries


def _about_calls(entries: list[Entry], dropped: list[int], moved: int = 0) -> list[int]:
    """Return the lines of the entries, without those that say where a function is given away."""
    lines = [entry.line + moved for entry in entries]
    return [line for line, entry in zip(lines, entries, strict=True) if entry.code == "CV010" or line in dropped]


def check(tmp_path: Path, source: str, start: str) -> list[str]:
    """Assert that the entries are at the calls whose coroutine is dropped, and return the code of these lines."""
    code, entries = _convert(tmp_path / "first", f"{HEADER}{source}")
    dropped = _run(code, start)
    # The imports, which come first, are all that may take another number of lines.
    moved = code.count("\n") - f"{HEADER}{source}".count("\n")
    assert _about_calls(entries, dropped, moved) == dropped, entries
    again, left = _convert(tmp_path / "second", code)
    assert (again, _about_calls(left, dropped)) == (code, dropped)
    lines = f"{HEADER}{source}".splitlines()
    return [lines[line - moved - 1].strip() for line in dropped]


@pytest.mark.parametrize(
    ("source", "start", "dropped"),
    [
        (f"{REPO}def f(x):\n    return bool(x.load(1))\n", "f(Repo())", ["return bool(x.load(1))"]),
        # A function in another one counts when it is given away.
        (
            (
                f"def make(app):\n    def load(key):\n        return {KWIK}\n    app.load = load\n    return app\n"
                "def f(x):\n    x.load(1)\n"
            ),
            "f(make(type('Q', (), {})()))",
            ["x.load(1)"],
        ),
        (
            (
                f"def g():\n    def count():\n        return {KWIK}\n    return count()\n"
                "def f(x):\n    return x.count()\n"
            ),
            "f(type('Q', (), {'count': lambda self: 1})())",
            [],
        ),
        # Sessions in functions that are ``async def`` already, and in items.
        (
            'async def f(world):\n    world["session"].delete(1)\n',
            "f({'session': Database()})",
            ['world["session"].delete(1)'],
        ),
        (
            'async def f(world):\n    s = world["session"]\n    s.delete(1)\n',
            "f({'session': Database()})",
            ["s.delete(1)"],
        ),
        ("async def f(request):\n    request.state.db.execute(1)\n", "f(Request())", ["request.state.db.execute(1)"]),
        (
            f'def f(world):\n    {KWIK}\n    world["session"].commit()\n',
            "f({'session': Database()})",
            ['world["session"].commit()'],
        ),
        # Sessions in functions that the event loop runs, and that nothing converts.
        (
            f"def make(db):\n    def save():\n        db.commit()\n    return save\n{ROUTE}make(session)()\n",
            "route(Database(), 1)",
            ["db.commit()"],
        ),
        (
            f"def save(ctx):\n    ctx['db'].commit()\n{ROUTE}save({{'db': session}})\n",
            "route(Database(), 1)",
            ["ctx['db'].commit()"],
        ),
        (
            (
                "class Unit:\n    def __init__(self):\n        self.all = []\n"
                "    def add(self, one):\n        self.all.append(one)\n"
                "    def save(self):\n        for one in self.all:\n            one.commit()\n"
                f"{ROUTE}unit = Unit()\n    unit.add(session)\n    unit.save()\n"
            ),
            "route(Database(), 1)",
            ["one.commit()"],
        ),
        (
            (
                "class Unit:\n    db = None\n    def save(self):\n        self.db.commit()\n"
                f"{ROUTE}unit = Unit()\n    unit.db = session\n    unit.save()\n"
            ),
            "route(Database(), 1)",
            ["self.db.commit()"],
        ),
        (
            f"def run(work, db):\n    work(db)\n{ROUTE}run(lambda db: db.commit(), session)\n",
            "route(Database(), 1)",
            ["run(lambda db: db.commit(), session)"],
        ),
        # The arguments of ``get``.
        ('class Book: ...\nasync def f(db):\n    db.get(Book, "IT")\n', "f(Database())", ['db.get(Book, "IT")']),
        ("async def f(d, k):\n    return d.get(k, 0), d.get(k, ())\n", "f({}, 1)", []),
        # A function that is ``async def`` already.
        (f"{CONVERTED_REPO}def r(x: Repo):\n    return bool(x.load(1))\n", "r(Repo())", ["return bool(x.load(1))"]),
        (f"{CONVERTED_REPO}def r(x):\n    x.load(1)\n", "r(Repo())", ["x.load(1)"]),
        # So is one that was corrected by hand, as the entry for ``inner.load`` says.
        (
            (
                f"{CONVERTED_REPO}class Svc:\n    def __init__(self, inner):\n        self.inner = inner\n"
                "    async def get(self, key):\n        return await self.inner.load(key)\n"
                "def use(x): ...\ndef f(s: Svc):\n    bool(s.get(1))\n    use(s.get(1))\n"
            ),
            "f(Svc(Repo()))",
            ["bool(s.get(1))", "use(s.get(1))"],
        ),
        # The conversion leaves no ``await`` in one that only enters the scope of a session.
        (
            (
                "class Log:\n    def record(self, one, db):\n        with session_scope(session=db) as s:\n"
                f"            s.add(one)\n{ROUTE}Log().record(1, session)\ndef f(log, db):\n    log.record(1, db)\n"
            ),
            "f(Log(), Database())",
            ["log.record(1, db)"],
        ),
        # One caller awaits what a function gives back, and another one does not.
        (
            (
                f"{CONVERTED_REPO}def f(x: Repo):\n    return x.load(1)\nasync def g(x):\n    await f(x)\n"
                "async def h(x):\n    await g(x)\n    bool(f(x))\n"
            ),
            "h(Repo())",
            ["return x.load(1)"],
        ),
        # A method that something is given, and that is called without being awaited.
        (
            f"{REPO}async def f(x):\n    await asyncio.to_thread(x.load, 1)\n",
            "f(Repo())",
            ["await asyncio.to_thread(x.load, 1)"],
        ),
        (f"{REPO}def f(x, pool):\n    pool.submit(x.load, 1)\n", "f(Repo(), asyncio)", ["pool.submit(x.load, 1)"]),
        (f"{REPO}def f(x):\n    partial(x.load, 1)()\n", "f(Repo())", ["partial(x.load, 1)()"]),
        (f"{REPO}def f(x):\n    list(map(x.load, [1]))\n", "f(Repo())", ["list(map(x.load, [1]))"]),
        (f"{REPO}def f(x):\n    sorted([1], key=x.load)\n", "f(Repo())", ["sorted([1], key=x.load)"]),
        (f'{REPO}def f(x):\n    getattr(x, "load")(1)\n', "f(Repo())", ['getattr(x, "load")(1)']),
        (f'{REPO}def f(x: Repo):\n    getattr(x, "load")(1)\n', "f(Repo())", ['getattr(x, "load")(1)']),
        (
            "async def f(db):\n    await asyncio.to_thread(db.commit)\n",
            "f(Database())",
            ["await asyncio.to_thread(db.commit)"],
        ),
        (
            "async def f(session: Session, pool):\n    pool.submit(session.commit)\n",
            "f(Database(), asyncio)",
            ["pool.submit(session.commit)"],
        ),
        (
            "async def f(pool):\n    pool.submit(crud_users.get, entity_id=1, context=None)\n",
            "f(asyncio)",
            ["pool.submit(crud_users.get, entity_id=1, context=None)"],
        ),
        (
            f"{CONVERTED_REPO}async def f(xs, x: Repo):\n    await asyncio.gather(*map(x.load, xs))\n",
            "f([1], Repo())",
            [],
        ),
        # What the body of a class has of a library, and what the object lacks.
        (
            f"{RELATED}def f(x: Book):\n    x.repos[0].load(1)\n",
            "f(Book(repos=[Repo()]))",
            ["x.repos[0].load(1)"],
        ),
        (
            (
                f"{REPO}class C:\n    def __init__(self):\n        self.x = {{}}\n"
                "    def f(self):\n        self.x.load(1)\n"
            ),
            "[setattr(c := C(), 'x', Repo()), c.f()]",
            ["self.x.load(1)"],
        ),
        (
            (
                f"def on(f):\n    TABLE.append(f)\ndef go():\n    @on\n    def load(key):\n        return {KWIK}\n"
                "def f(x):\n    go()\n    load = x[0]\n    load(1)\nTABLE = []\n"
            ),
            "f(TABLE)",
            ["load(1)"],
        ),
        # An object that is one of two, of which only the first is known.
        (
            (
                f"{REPO}{MEMORY}class C:\n    def __init__(self, x):\n        self.repo = Memory()\n"
                "        if x:\n            self.repo = Repo()\n    def f(self):\n        self.repo.load(1)\n"
            ),
            "C(1).f()",
            ["self.repo.load(1)"],
        ),
        (
            (
                f"{REPO}{MEMORY}repo = Memory()\ndef use():\n    global repo\n    repo = Repo()\n"
                "def f():\n    repo.load(1)\n"
            ),
            "(use(), f())",
            ["repo.load(1)"],
        ),
        (
            (
                f"{REPO}{MEMORY}class C:\n    repo = Memory()\n    def use(self):\n        self.repo = Repo()\n"
                "    def f(self):\n        self.repo.load(1)\n"
            ),
            "[c := C(), c.use(), c.f()]",
            ["self.repo.load(1)"],
        ),
        # Objects of which not everything is in sight.
        (
            (
                f"{REPO}class Proxy:\n    def __init__(self, inner):\n        self.inner = inner\n"
                "    def __getattr__(self, name):\n        return getattr(self.inner, name)\n"
                "def f(repo):\n    Proxy(repo).load(1)\n"
            ),
            "f(Repo())",
            ["Proxy(repo).load(1)"],
        ),
        (
            f"{REPO}def go(x):\n    x.load(1) if x else None\ndef f():\n    go({{}})\nTABLE = [go]\n",
            "(f(), TABLE[0](Repo()))",
            ["x.load(1) if x else None"],
        ),
        (
            (
                f"{REPO}class A:\n    def go(self, x): ...\nclass B(A):\n    def go(self, x):\n"
                "        x.load(1) if x else None\n"
                "def f():\n    B().go({})\ndef g(a: A, y):\n    a.go(y)\n"
            ),
            "(f(), g(B(), Repo()))",
            ["x.load(1) if x else None"],
        ),
        ('async def f(x):\n    db = x.get("db", None)\n    db.commit()\n', "f({'db': Database()})", ["db.commit()"]),
        (
            (
                f"class Item(BaseModel):\n    def load(self, key):\n        return {KWIK}\n"
                "def f(b: BaseModel):\n    b.load(1)\n"
            ),
            "f(Item())",
            ["b.load(1)"],
        ),
        (
            (
                f"{REPO}class C:\n    def __init__(self, repo):\n        self.repo = repo\n    @property\n"
                "    def load(self):\n        return self.repo.load\ndef f(c: C):\n    c.load(1)\n"
            ),
            "f(C(Repo()))",
            ["c.load(1)"],
        ),
        (f"{REPO}def f():\n    made(Repo()).load(1)\n", "f()", ["made(Repo()).load(1)"]),
        # Two calls on one line.
        (f"{REPO}def f(x):\n    x.load(1), x.load(1)\n", "f(Repo())", ["x.load(1), x.load(1)"] * 2),
    ],
)
def test_entries_stand_where_a_coroutine_is_dropped(
    tmp_path: Path, source: str, start: str, dropped: list[str]
) -> None:
    """There is one entry for each call whose coroutine is lost once the module is converted, and no other."""
    assert check(tmp_path, source, start) == dropped


REPO_OF = "    def __init__(self, x):\n        self.x = x\n"


@pytest.mark.parametrize(
    ("source", "advice", "corrected", "start"),
    [
        (
            "def f(x):\n    x.load(1)\ndef g(x):\n    f(x)\n",
            "make `f` an `async def` function, await the call there, and await what calls `f`",
            "async def f(x):\n    await x.load(1)\nasync def g(x):\n    await f(x)\n",
            "g(Repo())",
        ),
        (
            "@contextmanager\ndef f(x):\n    yield x.load(1)\n",
            "make it an `@asynccontextmanager`",
            (
                "from contextlib import asynccontextmanager\n@asynccontextmanager\nasync def f(x):\n"
                "    yield await x.load(1)\nasync def g(x):\n    async with f(x):\n        pass\n"
            ),
            "g(Repo())",
        ),
        (
            "async def f(x):\n    return any(x.load(y) for y in [1])\n",
            "use a list comprehension",
            "async def f(x):\n    return any([await x.load(y) for y in [1]])\n",
            "f(Repo())",
        ),
        (
            "async def f(x):\n    return sorted([1], key=lambda y: x.load(y))\n",
            "await what it needs before, and give the callback the results",
            "async def f(x):\n    found = {1: await x.load(1)}\n    return sorted([1], key=lambda y: found[y])\n",
            "f(Repo())",
        ),
        (
            "async def f(x):\n    await asyncio.to_thread(x.load, 1)\n",
            "call it in the event loop and not in a thread, and await the call",
            "async def f(x):\n    await x.load(1)\n",
            "f(Repo())",
        ),
        (
            "async def f(x):\n    list(map(x.load, [1]))\n",
            "call it in a loop of your own, and await each call",
            "async def f(x):\n    [await x.load(y) for y in [1]]\n",
            "f(Repo())",
        ),
        (
            "async def f(x):\n    partial(x.load, 1)()\n",
            "await what a call of the `partial` gives",
            "async def f(x):\n    await partial(x.load, 1)()\n",
            "f(Repo())",
        ),
        (
            (
                f"{MEMORY}class C:\n    def __init__(self, x):\n        self.x = Repo() if x else Memory()\n"
                "    def f(self):\n        self.x.load(1)\n"
            ),
            "make the method a coroutine in every class that may be there",
            (
                f"{MEMORY.replace('def', 'async def')}class C:\n    def __init__(self, x):\n"
                "        self.x = Repo() if x else Memory()\n    async def f(self):\n        await self.x.load(1)\n"
            ),
            "asyncio.gather(C(0).f(), C(1).f())",
        ),
    ],
)
def test_the_advice_can_be_followed(tmp_path: Path, source: str, advice: str, corrected: str, start: str) -> None:
    """Whoever does what an entry says has no coroutine left that is lost, and no entry."""
    _, [entry] = _convert(tmp_path / "before", f"{HEADER}{REPO}{source}")
    assert advice in (entry.fix or "")
    assert check(tmp_path / "after", f"{CONVERTED_REPO}{corrected}", start) == []


def _annotated(source: str, line: int, fix: str) -> tuple[str, str]:
    """
    Return the source with the annotation that an entry for a ``line`` asks for, and the name that has it.

    This does what the text says and knows nothing else: ``x: Repo`` goes where ``x`` is bound, and ``x: Repo = y`` in
    front of the call, which is made on ``x`` then.
    """
    found = re.search(r"; or (annotate|give) `(.+?)` .*, as in `((\w+): .+?)`,", fix)
    assert found is not None, fix
    verb, unknown, statement, name = found.groups()
    lines = source.splitlines(keepends=True)
    if verb == "annotate":
        place = re.compile(rf"(?<=[(, ]){unknown}(?=[,)]| = )")
        lines = [place.sub(statement, one) for one in lines]
    else:
        call = lines[line - 1]
        indent = call[: len(call) - len(call.lstrip())]
        lines[line - 1] = f"{indent}{statement}\n{call.replace(f'{unknown}.', f'{name}.')}"
    return "".join(lines), name


@pytest.mark.parametrize(
    ("source", "start"),
    [
        # Parameters and variables.
        (f"{REPO}def f(x):\n    x.load(1)\n", "f(Repo())"),
        (f"{REPO}def f(x, y=1):\n    x.load(y)\n", "f(Repo())"),
        (f"{REPO}def f(x):\n    y = x\n    y.load(1)\n", "f(Repo())"),
        ("async def f(db):\n    db.commit()\n", "f(Database())"),
        (f"{REPO}async def f(x):\n    await asyncio.to_thread(x.load, 1)\n", "f(Repo())"),
        # A relationship to one object or to several, and a field of Pydantic.
        (
            f"{RELATED}def f(book: Book):\n    book.repo.load(1)\n",
            "f((b := Book(), b.__dict__.update(repo=Repo()))[0])",
        ),
        (f"{RELATED}def f(book: Book):\n    book.repos[0].load(1)\n", "f(Book(repos=[Repo()]))"),
        (f"{RELATED}def f(book: Book):\n    for one in book.repos:\n        one.load(1)\n", "f(Book(repos=[Repo()]))"),
        *(
            (
                (
                    f"from typing import Any\nfrom pydantic import Field\n{REPO}class Book(BaseModel):\n    {field}\n"
                    "def f(book: Book):\n    book.repo.load(1)\n"
                ),
                "f(Book(repo=Repo()))",
            )
            for field in ("repo: Any", "repo: Any = None", "repo: Any = Field(default=None)")
        ),
        # Attributes, items, and what a loop or a tuple gives.
        (f"{REPO}class C:\n{REPO_OF}    def f(self):\n        self.x.load(1)\n", "C(Repo()).f()"),
        (f"{REPO}def f(x):\n    x[0].load(1)\n", "f([Repo()])"),
        (f"{REPO}def f(x, repo):\n    x[repo].load(1)\n", "f([Repo()], 0)"),
        (f"{REPO}def f(x):\n    for y in x:\n        y.load(1)\n", "f([Repo()])"),
        (f"{REPO}def f(x):\n    for repo in x:\n        repo.load(1)\n", "f([Repo()])"),
        (f"{REPO}async def f(x):\n    await asyncio.to_thread(x[0].load, 1)\n", "f([Repo()])"),
        (
            f"{REPO}import enum\nclass Kind(enum.Enum):\n    A = made(Repo())\ndef f(x: Kind):\n    x.value.load(1)\n",
            "f(Kind.A)",
        ),
        ("async def f(x):\n    _, session = x\n    session.commit()\n", "f((1, Database()))"),
        ("async def f(ctx):\n    ctx['db'].commit()\n", "f({'db': Database()})"),
        ("async def f(request):\n    request.state.db.commit()\n", "f(Request())"),
        # The callers of the function are converted with it.
        (
            (
                "class Box:\n    db = None\ndef save(box):\n    box.db.commit()\ndef work(box):\n    save(box)\n"
                f"{ROUTE}box = Box()\n    box.db = session\n    work(box)\n"
            ),
            "route(Database(), 1)",
        ),
    ],
)
def test_the_annotation_can_be_followed(tmp_path: Path, source: str, start: str) -> None:
    """With what the text asks for in the source, the conversion awaits the call, and there is no entry."""
    _, [entry] = _convert(tmp_path / "before", f"{HEADER}{source}")
    annotated, name = _annotated(source, entry.line - HEADER.count("\n"), entry.fix or "")
    assert annotated != source
    assert f"await {name}." in _convert(tmp_path / "annotated", f"{HEADER}{annotated}")[0]
    assert check(tmp_path / "after", annotated, start) == []


@pytest.mark.parametrize(
    ("source", "advice", "corrected"),
    [
        (
            "def f(x):\n    yield x.load(1)\n",
            "make it an async generator, which `async for` reads",
            (
                "async def rows(x):\n    yield await x.load(1)\n"
                "async def f(x):\n    async for _ in rows(x):\n        pass\n"
            ),
        ),
        (
            "async def f(x):\n    partial(x.load, 1)()\n",
            "await what a call of the `partial` gives",
            "async def f(x):\n    await partial(x.load, 1)()\n",
        ),
        (
            "def f(x):\n    x.load(1)\n",
            "make `f` an `async def` function, await the call there",
            "async def f(x):\n    found = x.load(1)\n    return await found\n",
        ),
        (
            "@contextmanager\ndef f(x):\n    yield x.load(1)\n",
            "make it an `@asynccontextmanager`, which `async with` enters",
            (
                "@asynccontextmanager\nasync def scope(x):\n    yield await x.load(1)\n"
                "async def f(x):\n    async with scope(x):\n        pass\n"
            ),
        ),
    ],
)
def test_what_was_corrected_counts(tmp_path: Path, source: str, advice: str, corrected: str) -> None:
    """A function that was corrected as an entry says gives a coroutine, which its callers may drop."""
    _, [entry] = _convert(tmp_path / "before", f"{HEADER}{REPO}{source}")
    assert advice in (entry.fix or "")
    caller = "from contextlib import asynccontextmanager\ndef g(x):\n    f(x)\n"
    assert check(tmp_path / "after", f"{CONVERTED_REPO}{caller}{corrected}", "g(Repo())") == ["f(x)"]
