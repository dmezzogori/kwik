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
