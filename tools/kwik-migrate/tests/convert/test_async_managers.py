"""Tests for a plain ``with`` on an ``@asynccontextmanager`` of the project, which somebody wrote as an entry says."""

from pathlib import Path

import pytest

from .snippets import Project, convert_files

IMPORTS = (
    "from collections.abc import AsyncIterator\nfrom contextlib import asynccontextmanager, contextmanager\n"
    "from kwik.crud import Context, NoUserCtx, crud_users\nfrom kwik.database import async_session_scope\n"
    "from sqlalchemy.ext.asyncio import AsyncSession\nfrom sqlalchemy.orm import Session\n"
)
GIVES = "async def scope(){}:\n    async with async_session_scope(session=made()) as session:\n        yield {}\n"
SCOPES = {
    "session": GIVES.format(" -> AsyncIterator[AsyncSession]", "session"),
    "context": GIVES.format(" -> AsyncIterator[NoUserCtx]", "Context(session=session, user=None)"),
    "bare": GIVES.format("", "session"),
}
GET = "crud_users.get(entity_id=1, context=None)"


def convert_(tmp_path: Path, scope: str, source: str, **files: str) -> Project:
    """Convert a module ``app.m`` that has a context manager in ``app.db``; no function of it is an async root."""
    others = {f"src/app/{name}.py": f"{IMPORTS}from app.db import scope\n{text}" for name, text in files.items()}
    db = {"src/app/db.py": f"{IMPORTS}@asynccontextmanager\n{SCOPES[scope]}"}
    settings = {"pyproject.toml": '[tool.kwik-migrate]\nkeep_sync = ["app.kept"]\n'}
    return convert_files(
        tmp_path, settings | db | {"src/app/m.py": f"{IMPORTS}from app.db import scope\n{source}"} | others
    )


def body(project: Project, name: str = "m") -> str:
    """Return the new source of a module, after its imports."""
    return project.files[f"src/app/{name}.py"].partition("from app.db import scope\n")[2]


@pytest.mark.parametrize(
    ("scope", "source", "expected"),
    [
        (
            "session",
            "def f():\n    with scope() as s:\n        s.add(1)\n        s.commit()\n",
            "async def f():\n    async with scope() as s:\n        s.add(1)\n        await s.commit()\n",
        ),
        (
            "context",
            "def f():\n    with scope() as ctx:\n        ctx.session.commit()\n",
            "async def f():\n    async with scope() as ctx:\n        await ctx.session.commit()\n",
        ),
        # The block does nothing with what it gives, or the function awaits something else.
        (
            "bare",
            "def f():\n    with scope():\n        print(1)\n",
            "async def f():\n    async with scope():\n        print(1)\n",
        ),
        (
            "bare",
            f"def f():\n    {GET}\n    with scope():\n        print(1)\n",
            f"async def f():\n    await {GET}\n    async with scope():\n        print(1)\n",
        ),
        (
            "session",
            "async def f():\n    with scope() as s:\n        await s.commit()\n",
            "async def f():\n    async with scope() as s:\n        await s.commit()\n",
        ),
        (
            "session",
            "def f():\n    with made() as x, scope() as s:\n        s.commit()\n",
            "async def f():\n    with made() as x:\n        async with scope() as s:\n            await s.commit()\n",
        ),
        # A context manager that enters another one.
        (
            "session",
            "@asynccontextmanager\nasync def outer():\n    with scope() as s:\n        yield s\n",
            "@asynccontextmanager\nasync def outer():\n    async with scope() as s:\n        yield s\n",
        ),
    ],
)
def test_a_with_becomes_async(tmp_path: Path, scope: str, source: str, expected: str) -> None:
    """A plain one raises, and what it gives is an async session, or has one."""
    found = convert_(tmp_path, scope, source)
    assert body(found) == expected
    assert found.codes == []


def test_a_context_manager_of_an_object(tmp_path: Path) -> None:
    """It is found by the class of the object."""
    source = (
        "class Database:\n    @asynccontextmanager\n    async def session(self) -> AsyncIterator[AsyncSession]:\n"
        "        yield made()\n"
        "class Books:\n    def __init__(self, db: Database):\n        self.db = db\n"
        "    def save(self):\n        with self.db.session() as s:\n            s.commit()\n"
    )
    found = body(convert_(tmp_path, "bare", source))
    assert (
        "    async def save(self):\n        async with self.db.session() as s:\n            await s.commit()\n" in found
    )


@pytest.mark.parametrize(
    "source",
    [
        "async def f():\n    async with scope() as s:\n        await s.commit()\n",
        "def f():\n    with made() as s:\n        s.commit()\n",
        "@contextmanager\ndef own():\n    yield 1\ndef f():\n    with own() as s:\n        s.commit()\n",
        # One that is a sync one in one of two branches.
        (
            "if made():\n    @contextmanager\n    def own():\n        yield 1\n"
            "else:\n    @asynccontextmanager\n    async def own():\n        yield 1\n"
            "def f():\n    with own() as s:\n        s.commit()\n"
        ),
    ],
)
def test_other_context_managers(tmp_path: Path, source: str) -> None:
    """What is right, or not known, stays as it is."""
    assert body(convert_(tmp_path, "session", source)) == source


@pytest.mark.parametrize(
    ("source", "expected"),
    [
        ("class A:\n    def __init__(self):\n        with scope() as s:\n            self.x = s.scalar(1)\n", "CV030"),
        ("@contextmanager\ndef outer():\n    with scope() as s:\n        yield s\n", "CV030"),
        ('if __name__ == "__main__":\n    with scope() as s:\n        s.commit()\n', "CV022"),
    ],
)
def test_a_with_where_nothing_can_await(tmp_path: Path, source: str, expected: str) -> None:
    """The ``with`` has the entry, and stays."""
    found = convert_(tmp_path, "session", source)
    assert body(found) == source
    [entry] = found.entries
    assert (entry.code, entry.severity) == (expected, "edit")
    assert "`app.db.scope`" in entry.message


def test_a_with_of_code_that_is_kept_sync(tmp_path: Path) -> None:
    """The setting keeps the function as it is, and the entry says that it cannot do this."""
    source = f"def main():\n    with scope() as s:\n        s.add(1)\n    {GET}\n"
    found = convert_(tmp_path, "session", "", kept=source)
    assert body(found, "kept") == source
    [entry] = found.entries
    assert (entry.code, "`app.kept.main` uses `app.db.scope`" in entry.message) == ("CV022", True)


# -- objects ---------------------------------------------------------------------------------------------------


UNIT = (
    "class Unit:\n    async def __aenter__(self){}:\n        self._own = create_async_session(engine)\n"
    "        return {}\n    async def __aexit__(self, *_):\n        await self._own.close()\n"
)
"""A context manager that somebody has written as the entry of its ``__enter__`` says."""
UNITS = {
    "typed": UNIT.format(" -> NoUserCtx", "Context(session=self._own, user=None)"),
    "bare": UNIT.format("", "Context(session=self._own, user=None)"),
    "itself": UNIT.format("", "self")
    + "    @property\n    def session(self) -> AsyncSession:\n        return self._own\n",
    "as Self": f"{UNIT.format(' -> Self', 'self')}    session: AsyncSession\n",
    "inherited": UNIT.format("", "Context(session=self._own, user=None)").replace("Unit", "Base")
    + "class Unit(Base): ...\n",
    "abstract": UNIT.format("", "Context(session=self._own, user=None)").replace(
        "Unit", "Unit(AbstractAsyncContextManager)"
    ),
}
OF_UNITS = (
    "from contextlib import AbstractAsyncContextManager\nfrom typing import Self\n"
    "from kwik.database import create_async_engine, create_async_session\nengine = create_async_engine(1)\n"
)
USE = "it.session.commit()"


def with_unit(tmp_path: Path, unit: str, source: str) -> Project:
    """Convert a module with a class of ``UNITS``, or another one."""
    return convert_(tmp_path, "session", f"{OF_UNITS}{UNITS.get(unit, unit)}{source}")


@pytest.mark.parametrize("unit", UNITS)
def test_an_object_that_only_async_with_enters(tmp_path: Path, unit: str) -> None:
    """It is like a function under ``asynccontextmanager``, and what its ``__aenter__`` gives has its type."""
    result = with_unit(tmp_path, unit, f"def f():\n    with Unit() as it:\n        {USE}\n")
    assert body(result).endswith(f"async def f():\n    async with Unit() as it:\n        await {USE}\n")
    assert result.codes == []


def test_an_object_with_a_session_of_a_factory_of_1_x(tmp_path: Path) -> None:
    """What the object gives is followed to the factory, which becomes an async one."""
    unit = UNIT.format("", "self._own").replace("create_async_session(engine)", "create_session(create_engine(1))")
    use = "def f():\n    with Unit() as it:\n        it.commit()\n"
    source = f"from kwik.database import create_engine, create_session\n{unit}{use}"
    result = convert_(tmp_path, "session", source)
    assert "self._own = create_async_session(create_async_engine(1))" in body(result)
    assert body(result).endswith("async def f():\n    async with Unit() as it:\n        await it.commit()\n")
    assert result.codes == []


@pytest.mark.parametrize(
    ("source", "expected"),
    [
        (
            f"async def f():\n    with Unit() as it:\n        {USE}\n",
            f"async def f():\n    async with Unit() as it:\n        await {USE}\n",
        ),
        (
            "def f():\n    with Unit():\n        print(1)\n",
            "async def f():\n    async with Unit():\n        print(1)\n",
        ),
        # An object that is made before, or that another one has.
        (
            f"def f():\n    unit = Unit()\n    with unit as it:\n        {USE}\n",
            f"async def f():\n    unit = Unit()\n    async with unit as it:\n        await {USE}\n",
        ),
        (
            (
                "class A:\n    def __init__(self):\n        self.unit = Unit()\n"
                f"    def f(self):\n        with self.unit as it:\n            {USE}\n"
            ),
            f"    async def f(self):\n        async with self.unit as it:\n            await {USE}\n",
        ),
        (
            f"def make() -> Unit:\n    return Unit()\ndef f():\n    with make() as it:\n        {USE}\n",
            f"async def f():\n    async with make() as it:\n        await {USE}\n",
        ),
        (
            f"def make():\n    return Unit()\ndef f():\n    with make() as it:\n        {USE}\n",
            f"async def f():\n    async with make() as it:\n        await {USE}\n",
        ),
        # What a function gives, in a variable.
        (
            "def f():\n    held = scope()\n    with held as s:\n        s.commit()\n",
            "async def f():\n    held = scope()\n    async with held as s:\n        await s.commit()\n",
        ),
        (
            "def f():\n    held = scope()\n    with held:\n        print(1)\n",
            "async def f():\n    held = scope()\n    async with held:\n        print(1)\n",
        ),
    ],
)
def test_where_an_object_is_entered(tmp_path: Path, source: str, expected: str) -> None:
    """The class of the object says it, wherever that comes from."""
    result = with_unit(tmp_path, "typed", source)
    assert body(result).endswith(expected)
    assert result.codes == []


LEFT = [
    # One that ``with`` can enter as well, or of which that is not known.
    f"{UNITS['typed']}    def __enter__(self): ...\n    def __exit__(self, *_): ...\n",
    "class Base:\n    def __enter__(self): ...\n    def __exit__(self, *_): ...\n"
    + UNITS["typed"].replace("Unit", "Unit(Base)"),
    UNITS["typed"].replace("Unit", "Unit(Vendor)") + "from vendor import Vendor\n",
    "class Unit:\n    def __enter__(self): ...\n    def __exit__(self, *_): ...\n",
]


@pytest.mark.parametrize("unit", LEFT)
def test_objects_that_with_may_enter(tmp_path: Path, unit: str) -> None:
    """They stay as they are."""
    source = "def f():\n    with Unit():\n        print(1)\n"
    assert body(with_unit(tmp_path, unit, source)).endswith(source)


@pytest.mark.parametrize(
    "source",
    [
        "def f(x):\n    held = scope() if x else made()\n    with held:\n        print(1)\n",
        "def f(x):\n    held = scope()\n    held = made(held)\n    with held:\n        print(1)\n",
    ],
)
def test_a_variable_with_something_else(tmp_path: Path, source: str) -> None:
    """It is not certain what is entered."""
    assert body(convert_(tmp_path, "session", source)) == source


WAYS = {
    "a helper": "def make():\n    return scope()\ndef f():\n    with make() as s:\n        s.commit()\n",
    "a helper with an annotation": (
        "from contextlib import AbstractAsyncContextManager\n"
        "def make() -> AbstractAsyncContextManager[AsyncSession]:\n    return scope()\n"
        "def f():\n    with make() as s:\n        s.commit()\n"
    ),
    "an attribute": (
        "class A:\n    def __init__(self):\n        self.scope = scope()\n"
        "    def f(self):\n        with self.scope as s:\n            s.commit()\n"
    ),
    "an attribute with the function": (
        "class A:\n    def __init__(self, make):\n        self.make = make\n"
        "    def f(self):\n        with self.make() as s:\n            s.commit()\nA(scope)\n"
    ),
    "a parameter": "def f(make):\n    with make() as s:\n        s.commit()\nf(scope)\n",
    "a table": "SCOPES = {'a': scope}\ndef f(x):\n    with SCOPES[x]() as s:\n        s.commit()\n",
    "a partial": (
        "from functools import partial\nOWN = partial(scope)\ndef f():\n    with OWN() as s:\n        s.commit()\n"
    ),
    "a conditional": (
        "from contextlib import nullcontext\n"
        "def f(x):\n    with nullcontext(x) if x else scope() as s:\n        s.commit()\n"
    ),
    "a variable with one of two": (
        "def f(x):\n    held = scope() if x else made()\n    with held as s:\n        s.commit()\n"
    ),
    "a dependency": (
        "from fastapi import APIRouter, Depends\nrouter = APIRouter()\ndef make():\n    return scope\n"
        "@router.get('/')\ndef f(held=Depends(make)):\n    with held() as s:\n        s.commit()\n"
    ),
    "a function of a class": (
        "class A:\n    @asynccontextmanager\n    async def open(self):\n        yield 1\n"
        "    def make(self):\n        return self.open()\n"
        "    def f(self):\n        with self.make() as s:\n            s.commit()\n"
    ),
}
"""Ways from an ``@asynccontextmanager`` to a ``with`` that do not prove what is entered."""


def test_a_context_manager_that_a_fixture_gives(tmp_path: Path) -> None:
    """What runs a test awaits it, so there is nothing to say of what calls it."""
    conftest = (
        "import pytest\nfrom contextlib import asynccontextmanager\n@pytest.fixture\ndef scope(session):\n"
        "    @asynccontextmanager\n    async def _scope():\n        await session.flush()\n        yield session\n"
        "    return _scope\n"
    )
    test = "def test_a(scope):\n    with scope() as found:\n        assert found\n"
    files = {"src/app/m.py": "", "tests/conftest.py": conftest, "tests/test_m.py": test}
    [entry] = convert_files(tmp_path, files).entries
    assert (entry.code, entry.fix) == ("CV022", "write `async with`, in an `async def` function")


LENDING = f"{IMPORTS}@contextmanager\ndef lent(session: Session):\n    yield session\n"
LENT = (
    "from contextlib import contextmanager\nimport pytest\nfrom app.db import lent\n"
    "pytest_plugins = ('kwik.testing.fixtures',)\n@pytest.fixture\ndef opened(session):\n"
    "    @contextmanager\n    def _open():\n        yield session\n    return _open()\n"
    "@pytest.fixture\ndef opener(session):\n    @contextmanager\n    def _open() -> 'Session':\n        yield session\n"
    "    return _open\n@pytest.fixture\ndef lending(session):\n    held = lent(session)\n    return held\n"
    "@pytest.fixture\ndef through(lending):\n    yield lending\n"
)


LENDS = (
    "    held = lent(session)\n    with held as s:\n        s.scalar(1)\n",
    "    def make():\n        return lent(session)\n    with make() as s:\n        s.scalar(1)\n",
)


@pytest.mark.parametrize(
    ("given", "body"),
    [
        *((name, f"    with {name} as s:\n        s.scalar(1)\n") for name in ("opened", "lending", "through")),
        *(("session", body) for body in LENDS),
        ("opener", "    with opener() as s:\n        s.scalar(1)  # CV010\n"),
    ],
)
def test_a_plain_context_manager_that_a_test_enters(tmp_path: Path, given: str, body: str) -> None:
    """It stays one: only what it gives is async, and ``async with`` would raise."""
    test = f"from app.db import lent\ndef test_a({given}):\n{body}"
    found = convert_files(tmp_path, {"src/app/db.py": LENDING, "tests/conftest.py": LENT, "tests/test_m.py": test})
    assert [entry.code for entry in found.entries] == ["CV010"] * body.count("CV010")
    expected = body if "CV010" in body else body.replace("s.scalar", "await s.scalar")
    assert found.files["tests/test_m.py"].endswith(f":\n{expected}")


@pytest.mark.parametrize("body", LENDS)
def test_a_plain_context_manager_that_the_application_enters(tmp_path: Path, body: str) -> None:
    """The same goes there for one in a variable, or that a helper gives."""
    source = f"{IMPORTS}from app.db import lent\ndef f(session: Session):\n{body}"
    found = convert_files(tmp_path, {"src/app/db.py": LENDING, "src/app/m.py": source})
    assert found.entries == []
    assert found.files["src/app/m.py"].endswith(f":\n{body.replace('s.scalar', 'await s.scalar')}")


@pytest.mark.parametrize("way", WAYS)
def test_a_context_manager_that_comes_another_way(tmp_path: Path, way: str) -> None:
    """The ``with`` stays, and has one entry that names the function; written as it says, it has none."""
    source, holder = WAYS[way], "app.m.A.f" if "class A:" in WAYS[way] else "app.m.f"
    result = convert_(tmp_path / "first", "session", source)
    [entry] = [entry for entry in result.entries if entry.code == "CV022"]
    manager = "app.m.A.open" if way == "a function of a class" else "app.db.scope"
    assert (entry.code, entry.severity, entry.fix) == (
        "CV022",
        "edit",
        "write `async with`, in an `async def` function, and await what calls that",
    )
    assert f"`{holder}` has a plain `with` for what `{manager}` gives, which only `async with` can" in entry.message
    [entered] = [line for line in body(result).splitlines() if line.strip().startswith("with ")]
    assert result.files["src/app/m.py"].splitlines()[entry.line - 1] == entered
    corrected = source.replace("    with ", "    async with ").replace("def f(", "async def f(")
    again = convert_(tmp_path / "again", "session", corrected)
    assert not any("plain `with`" in one.message for one in again.entries)


PLACES = {
    "a context manager": (
        "@contextmanager\ndef f():\n    with make() as s:\n        yield s\n",
        "make it an `@asynccontextmanager`, which `async with` enters",
    ),
    "an init": (
        "class A:\n    def __init__(self):\n        with make() as s:\n            self.x = s\n",
        "await it before, and give the object what it needs",
    ),
    "a thread": (
        "import threading\ndef f():\n    with make() as s:\n        print(s)\nthreading.Thread(target=f).start()\n",
        "make `f` an `async def` with an async session, and await it in the place of the thread",
    ),
    "what a thread calls": (
        (
            "import threading\ndef f():\n    with make() as s:\n        print(s)\n"
            "def work():\n    f()\nthreading.Thread(target=work).start()\n"
        ),
        "make `f` an `async def` with an async session, and await it in the place of the thread",
    ),
}


@pytest.mark.parametrize("place", PLACES)
def test_a_context_manager_that_comes_another_way_where_nothing_can_await(tmp_path: Path, place: str) -> None:
    """The function around the ``with`` is no coroutine with ``async def`` alone."""
    source, fix = PLACES[place]
    result = convert_(tmp_path, "bare", f"def make():\n    return scope()\n{source}")
    assert [(entry.code, entry.fix) for entry in result.entries] == [("CV022", fix)]


def test_a_context_manager_around_another_one(tmp_path: Path) -> None:
    """The advice, carried out as it is written, leaves nothing to say, and the rest to the conversion."""
    source = PLACES["a context manager"][0].replace("@contextmanager\ndef", "@asynccontextmanager\nasync def")
    source = f"def make():\n    return scope()\n{source.replace('    with', '    async with')}"
    result = convert_(tmp_path, "bare", f"{source}def g():\n    with f() as s:\n        print(s)\n")
    assert result.codes == []
    assert "async def g():\n    async with f() as s:\n" in body(result)


OWN = "@contextmanager\ndef own():\n    yield 1\n"
UNIT_OF_BOTH = "class Unit:\n    def __enter__(self): ...\n    def __exit__(self, *_): ...\n"
BOTH = {
    "a helper": (
        f"{OWN}def make(x):\n    return own() if x else scope()\ndef f(x):\n    with make(x) as s:\n        print(s)\n"
    ),
    "an attribute": (
        f"{OWN}class A:\n    def __init__(self, make):\n        self.make = make\n    def f(self):\n"
        "        with self.make() as s:\n            print(s)\nA(own)\nA(scope)\n"
    ),
    "a variable": (
        f"{OWN}def f():\n    held = own()\n    with held as s:\n        print(s)\n    held = scope()\n    print(held)\n"
    ),
    "a table": f"{OWN}TABLE = [own, scope]\ndef f(x):\n    with TABLE[x]() as s:\n        print(s)\n",
    "an object": (
        f"{UNIT_OF_BOTH}def make(x):\n    return Unit() if x else scope()\n"
        "def f(x):\n    with make(x) as s:\n        print(s)\n"
    ),
}


@pytest.mark.parametrize("way", BOTH)
def test_a_with_that_gets_either_kind(tmp_path: Path, way: str) -> None:
    """It may be right as it is, so there is something to look at and not to change."""
    [entry] = convert_(tmp_path, "bare", BOTH[way]).entries
    sync = "app.m.Unit.__enter__" if way == "an object" else "app.m.own"
    assert (entry.code, entry.severity) == ("CV022", "review")
    assert "may get what `app.db.scope` gives, which only `async with` can enter" in entry.message
    assert entry.message.endswith(f", or what `{sync}` gives")
    assert (entry.fix or "").startswith("if it gets the first, write `async with`")


def test_a_context_manager_that_comes_another_way_to_a_coroutine(tmp_path: Path) -> None:
    """There is only the ``with`` to write in another way."""
    source = WAYS["a table"].replace("def f(", "async def f(")
    [entry] = [one for one in convert_(tmp_path, "bare", source).entries if one.code == "CV022"]
    assert entry.fix == "write `async with`"


@pytest.mark.parametrize(
    "source",
    [
        # What ``with`` can enter, and what is not known.
        (
            "@contextmanager\ndef own():\n    yield 1\ndef make():\n    return own()\n"
            "def f():\n    with make():\n        print(1)\n"
        ),
        "def make():\n    return made(scope)\ndef f():\n    with make():\n        print(1)\n",
        (
            "if made():\n    @contextmanager\n    def own():\n        yield 1\n"
            "else:\n    @asynccontextmanager\n    async def own():\n        yield 1\n"
            "def make():\n    return own()\ndef f():\n    with make():\n        print(1)\n"
        ),
        "def f():\n    with made(scope()):\n        print(1)\n",
        "def make():\n    return scope()\nasync def f():\n    async with make():\n        print(1)\n",
    ],
)
def test_ways_from_something_else(tmp_path: Path, source: str) -> None:
    """There is nothing to say of the ``with``."""
    assert "CV022" not in convert_(tmp_path, "session", source).codes


def test_a_with_in_a_task_that_is_left(tmp_path: Path) -> None:
    """The task has its entry, which comes first."""
    source = (
        "import celery\ndef make():\n    return scope()\n@celery.shared_task(bind=True)\ndef task(self):\n"
        "    with make() as s:\n        s.commit()\n"
        f"    {GET}\n"
    )
    assert "CV022" not in convert_(tmp_path, "session", source).codes


@pytest.mark.parametrize(
    ("source", "code"),
    [
        (f"class A:\n    def __init__(self):\n        with Unit() as it:\n            {USE}\n", "CV030"),
        (f'{"if __name__ == "}"__main__":\n    with Unit() as it:\n        {USE}\n', "CV022"),
        ('if __name__ == "__main__":\n    held = scope()\n    with held as s:\n        s.commit()\n', "CV022"),
    ],
)
def test_an_object_where_nothing_can_await(tmp_path: Path, source: str, code: str) -> None:
    """The ``with`` has the entry."""
    result = with_unit(tmp_path, "typed", source)
    assert body(result).endswith(source)
    assert [(entry.code, entry.severity) for entry in result.entries] == [(code, "edit")]
    line = body(result).splitlines()[result.entries[0].line - 1 - IMPORTS.count("\n") - 1]
    assert line.strip().startswith("with ")
