"""Tests for the annotations of converted code."""

from dataclasses import replace
from pathlib import Path

import pytest
from kwik_migrate.convert.config import Config
from kwik_migrate.convert.pipeline import HOOKS
from kwik_migrate.convert.transform import ModuleTransformer

from .conftest import analyse_, project
from .snippets import convert_files, convert_module

HEADER = (
    "import collections.abc\nimport typing\nfrom collections.abc import Callable, Generator, Iterable, Iterator\n"
    "from typing import Annotated, Optional, Union\nfrom fastapi import Depends\n"
    "from kwik.database import create_engine, create_session, create_session_factory\n"
    "from sqlalchemy import Engine\nfrom sqlalchemy import create_engine as plain\n"
    "from sqlalchemy.orm import Session, sessionmaker\nimport sqlalchemy.orm\n"
    "def get_db() -> Session:\n    return create_session(create_engine(1))\ndef use():\n    get_db().commit()\n"
)


def converted(tmp_path: Path, body: str) -> str:
    """Return the new code after the header."""
    changed = convert_module(tmp_path, f"{HEADER}{body}")
    compile(changed, "m", "exec")
    return changed.partition("async def use():\n    await get_db().commit()\n")[2]


@pytest.mark.parametrize(
    ("annotation", "expected"),
    [
        ("Session", "AsyncSession"),
        ("Session | None", "AsyncSession | None"),
        ("None|Session", "None|AsyncSession"),
        ("Optional[Session]", "Optional[AsyncSession]"),
        ("Union[Session, None]", "Union[AsyncSession, None]"),
        ("typing.Optional[sqlalchemy.orm.Session]", "typing.Optional[AsyncSession]"),
        ("Annotated[Session, Depends(get_db)]", "Annotated[AsyncSession, Depends(get_db)]"),
        ("Annotated[Session | None, Depends(get_db), 1]", "Annotated[AsyncSession | None, Depends(get_db), 1]"),
        ("'Session'", "'AsyncSession'"),
        ('"Session | None"', '"AsyncSession | None"'),
        ("Optional['Session']", "Optional['AsyncSession']"),
        ("'Annotated[\"Session\", Depends(get_db)]'", "'Annotated[\"AsyncSession\", Depends(get_db)]'"),
        # no table says anything of a value that is a class, or a function that gives something else
        ("Callable[[Session], int]", "Callable[[Session], int]"),
        ("type[Session]", "type[Session]"),
    ],
)
def test_parameters(tmp_path: Path, annotation: str, expected: str) -> None:
    """The class changes where it says what the value is."""
    use = "s.commit()" if expected != annotation else "print(s)"
    awaited = f"await {use}" if expected != annotation else use
    source = f"def f(s: {annotation}, x: Session):\n    {use}\n    x.commit()\n"
    changed = f"async def f(s: {expected}, x: AsyncSession):\n    {awaited}\n    await x.commit()\n"
    assert converted(tmp_path, source) == changed


def test_a_parameter_with_sessions_in_it(tmp_path: Path) -> None:
    """The class of its items changes, with the calls on them."""
    source = "def f(s: list[Session]):\n    for one in s:\n        one.commit()\n"
    assert converted(tmp_path, source) == (
        "async def f(s: list[AsyncSession]):\n    for one in s:\n        await one.commit()\n"
    )


@pytest.mark.parametrize(
    "annotation",
    [
        r'"Annotated[Session, Depends(get_db), \"the session\"]"',
        r'"Annotated[\"Session\", Depends(get_db)]"',
        r"'Annotated[Session, Depends(get_db), \'\\n\']'",
        r"'\x53ession'",
    ],
)
def test_an_annotation_with_an_escape(tmp_path: Path, annotation: str) -> None:
    """What stands in quotes is not what the source has there, so the text stays, with the import that it names."""
    source = f"def f(s: {annotation} = Depends(get_db)):\n    s.commit()\n"
    changed = f"async def f(s: {annotation} = Depends(get_db)):\n    await s.commit()\n"
    assert converted(tmp_path, source) == changed


def test_every_kind_of_parameter(tmp_path: Path) -> None:
    """Also those by position or by name alone, and what is unpacked."""
    source = (
        "def f(a: Session, /, b: Session = 1, *c: Session, d: Session, **e: Session):\n    a.commit()\n    d.commit()\n"
    )
    changed = converted(tmp_path, source)
    assert changed.startswith("async def f(a: AsyncSession, /, b: AsyncSession = 1, *c: ")
    assert ", d: AsyncSession, **e: " in changed


def test_only_the_parameters_of_the_table(tmp_path: Path) -> None:
    """A function may have a session of each kind."""
    source = (
        "def get_old():\n    return Session(plain('x'))\n"
        "def f(s: Session = Depends(get_db), old: Session = Depends(get_old)):\n    s.commit()\n    old.commit()\n"
    )
    assert converted(tmp_path, source).endswith(
        "async def f(s: AsyncSession = Depends(get_db), old: Session = Depends(get_old)):\n"
        "    await s.commit()\n    old.commit()\n"
    )


RESULTS = [
    ("Iterator[Session]", "AsyncIterator[AsyncSession]"),
    ("Iterable[Session]", "AsyncIterable[AsyncSession]"),
    ("Generator[Session, None, None]", "AsyncGenerator[AsyncSession, None]"),
    ("Generator[Session]", "AsyncGenerator[AsyncSession]"),
    ("typing.Iterator[Session]", "typing.AsyncIterator[AsyncSession]"),
    ("collections.abc.Generator[Session, None, None]", "collections.abc.AsyncGenerator[AsyncSession, None]"),
    ("'Iterator[Session]'", "'AsyncIterator[AsyncSession]'"),
    ('Iterator["Session"]', 'AsyncIterator["AsyncSession"]'),
    ("'Generator[Session, None, None]'", "'AsyncGenerator[AsyncSession, None]'"),
    ("Iterator", "AsyncIterator"),
    ("'Iterator'", "'AsyncIterator'"),
]


@pytest.mark.parametrize(("annotation", "expected"), RESULTS)
def test_what_a_generator_gives(tmp_path: Path, annotation: str, expected: str) -> None:
    """An async generator gives an async iterator."""
    source = f"def g() -> {annotation}:\n    s = get_db()\n    yield s\n    s.close()\ndef h(s=Depends(g)): ...\n"
    changed = (
        f"async def g() -> {expected}:\n    s = get_db()\n    yield s\n    await s.close()\ndef h(s=Depends(g)): ...\n"
    )
    assert converted(tmp_path, source) == changed


def test_a_generator_of_something_else(tmp_path: Path) -> None:
    """Only the iterator changes then, and one that is returned stays sync."""
    source = (
        "def g(s: Session) -> Iterator[int]:\n    yield s.scalar(1)\ndef h(s=Depends(g)): ...\n"
        "def f(s: Session) -> Iterator[int]:\n    return iter(s.scalar(1))\n"
    )
    assert converted(tmp_path, source) == (
        "async def g(s: AsyncSession) -> AsyncIterator[int]:\n    yield await s.scalar(1)\ndef h(s=Depends(g)): ...\n"
        "async def f(s: AsyncSession) -> Iterator[int]:\n    return iter(await s.scalar(1))\n"
    )


def test_a_generator_that_stays_sync(tmp_path: Path) -> None:
    """Nothing registers it, so it gives the iterator that it gave."""
    source = "def g() -> Iterator[int]:\n    yield 1\ndef f(s: Session):\n    return s.scalar(g())\n"
    assert converted(tmp_path, source) == (
        "def g() -> Iterator[int]:\n    yield 1\nasync def f(s: AsyncSession):\n    return await s.scalar(g())\n"
    )


def test_what_a_function_returns(tmp_path: Path) -> None:
    """A factory says what it makes, in brackets too, whether or not it is converted itself."""
    source = (
        "def e() -> Engine | None:\n    return create_engine(1)\n"
        "def m() -> sessionmaker[Session]:\n    return create_session_factory(e())\n"
        "def f():\n    m()().commit()\n"
    )
    assert converted(tmp_path, source) == (
        "def e() -> AsyncEngine | None:\n    return create_async_engine(1)\n"
        "def m() -> async_sessionmaker[AsyncSession]:\n    return create_async_session_factory(e())\n"
        "async def f():\n    await m()().commit()\n"
    )


def test_attributes(tmp_path: Path) -> None:
    """The annotations in the body of a class, of what async code uses."""
    source = (
        "class A:\n    session: Session\n    other: 'Session | None' = None\n    name: str\n"
        "    def f(self):\n        self.session.commit()\n        self.other.commit()\n"
    )
    assert converted(tmp_path, source) == (
        "class A:\n    session: AsyncSession\n    other: 'AsyncSession | None' = None\n    name: str\n"
        "    async def f(self):\n        await self.session.commit()\n        await self.other.commit()\n"
    )


def test_variables(tmp_path: Path) -> None:
    """The annotations of variables, of a function or a module, and of attributes that a method sets."""
    source = (
        "e: Engine = create_engine(1)\nold: Engine = plain('x')\n"
        "class A:\n    def __init__(self, s: Session):\n        self.s: 'Session' = s\n"
        "def f(s: Session):\n    a: Session | None = create_session(e)\n    b: Session = Session(old)\n    a.commit()\n"
        "    b.commit()\n    A(s).s.commit()\n"
    )
    assert converted(tmp_path, source) == (
        "e: AsyncEngine = create_async_engine(1)\nold: Engine = plain('x')\n"
        "class A:\n    def __init__(self, s: AsyncSession):\n        self.s: 'AsyncSession' = s\n"
        "async def f(s: AsyncSession):\n    a: AsyncSession | None = create_async_session(e)\n"
        "    b: Session = Session(old)\n    await a.commit()\n    b.commit()\n    await A(s).s.commit()\n"
    )


@pytest.mark.parametrize("form", ["Dep = {}", "Dep: typing.TypeAlias = {}", "type Dep = {}"])
def test_aliases(tmp_path: Path, form: str) -> None:
    """The class in an alias that stands for async sessions alone, and none in what else the module assigns."""
    alias = f"{form}\nx = Session"
    source = f"{alias.format('Annotated[Session, Depends(get_db)]')}\ndef f(s: Dep):\n    s.commit()\n"
    changed = (
        f"{alias.format('Annotated[AsyncSession, Depends(get_db)]')}\nasync def f(s: Dep):\n    await s.commit()\n"
    )
    assert converted(tmp_path, source) == changed


def test_an_alias_for_both_kinds(tmp_path: Path) -> None:
    """It stays, and so do the calls on what is sync."""
    source = (
        "Dep = Optional[Session]\ndef f(s: Dep):\n    s.commit()\n"
        "def g(s: Dep):\n    s.commit()\ng(Session(plain('x')))\n"
    )
    assert converted(tmp_path, source) == source.replace("def f(s: Dep):\n    s", "async def f(s: Dep):\n    await s")


def test_another_name_of_the_class(tmp_path: Path) -> None:
    """It may be used for both kinds, so the async class takes its place where the session is one."""
    source = "Db = Session\ndef f(s: Db):\n    s.commit()\n    return Db(plain('x'))\n"
    assert converted(tmp_path, source) == (
        "Db = Session\nasync def f(s: AsyncSession):\n    await s.commit()\n    return Db(plain('x'))\n"
    )


@pytest.mark.parametrize(
    ("parameter", "expected"),
    [
        ("x: tuple[Session, int]", "x: tuple[AsyncSession, int]"),
        ("x: 'list[Session] | None'", "x: 'list[AsyncSession] | None'"),
        ("x: dict[str, list[Session]]", "x: dict[str, list[AsyncSession]]"),
        ("x: collections.abc.Sequence['Session']", "x: collections.abc.Sequence['AsyncSession']"),
        ("x: typing.Tuple[Session, ...]", "x: typing.Tuple[AsyncSession, ...]"),
        ("x: Annotated[list[Session], Session]", "x: Annotated[list[AsyncSession], Session]"),
        ("*x: Session", "*x: AsyncSession"),
        ("**x: Session | None", "**x: AsyncSession | None"),
        # these are no containers: nothing in them is an object that the parameter has
        ("x: list[Session] | type[Session]", "x: list[AsyncSession] | type[Session]"),
        ("x: list[Session] | Callable[[Session], int]", "x: list[AsyncSession] | Callable[[Session], int]"),
        ("x: Callable[[], Session]", "x: Callable[[], AsyncSession]"),
        ("x: 'Callable[[Engine], Session] | None'", "x: 'Callable[[AsyncEngine], AsyncSession] | None'"),
        ("x: list[Session] | typing.Literal['Session']", "x: list[AsyncSession] | typing.Literal['Session']"),
    ],
)
def test_the_parameters_that_the_table_lists(tmp_path: Path, parameter: str, expected: str) -> None:
    """The class changes inside the types of containers too, and in what a function takes any number of."""
    symbols = project(tmp_path, {"src/app/m.py": f"{HEADER}def f({parameter}): ...\n"})
    analysis = replace(analyse_(tmp_path, symbols), retyped_functions={"app.m.f": ("x",)})
    module = symbols.index.modules["app.m"]
    transformer = ModuleTransformer(analysis, symbols.manifest, Config.load(tmp_path), module, HOOKS)
    assert transformer.rewrite().endswith(f"def f({expected}): ...\n")


def test_a_factory_in_the_place_of_a_callable(tmp_path: Path) -> None:
    """The annotation and what is done with the session change, so an entry says that the default has to change too."""
    source = (
        "def f(new: Callable[[Engine], Session] = create_session):\n"
        "    with new(create_engine(1)) as s:\n        s.commit()\n"
    )
    done = convert_files(tmp_path, {"src/app/m.py": f"{HEADER}{source}"})
    assert done.files["src/app/m.py"].endswith(
        "async def f(new: Callable[[AsyncEngine], AsyncSession] = create_session):\n"
        "    async with new(create_async_engine(1)) as s:\n        await s.commit()\n"
    )
    assert done.codes == ["CV011"]
    assert "give `kwik.database.create_async_session` in its place" in done.entries[0].fix
