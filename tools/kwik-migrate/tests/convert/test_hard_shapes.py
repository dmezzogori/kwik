"""
One project in which all rules meet, with the shapes that are hard to convert: what becomes of it, and all its entries.

``fixtures/hard_shapes`` has a module for each shape, and routes in ``app.api`` that lead to most of them.
"""

import shutil
from collections.abc import Mapping
from pathlib import Path

import pytest
from kwik_migrate import cli
from kwik_migrate.convert.analysis import Analysis
from kwik_migrate.convert.pipeline import ConvertResult

from .conftest import FIXTURES
from .snippets import check_nothing_is_forgotten, convert_analysed

PROJECT = FIXTURES / "hard_shapes"

SAME = "="
ENTRIES = [
    ("src/app/after_commit_queue.py:10: CV072 [edit]", SAME),
    ("src/app/after_commit_queue.py:11: CV072 [edit]", SAME),
    # The override that it calls has to take the parameter, and then the call has to give it.
    ("src/app/api.py:32: CV023 [edit]", SAME),
    ("src/app/bound_task.py:13: CV040 [edit]", SAME),
    # The function of the table that only uses a session: it stays sync until it is in ``async_roots``.
    ("src/app/commands.py:23: CV021 [edit]", SAME),
    ("src/app/commands.py:27: CV022 [edit]", SAME),
    ("src/app/grants_any.py:17: CV035 [edit]", SAME),
    # It is a coroutine by the second run, and what is left to do is the same.
    ("src/app/grants_any.py:23: CV034 [edit]", "src/app/grants_any.py:23: CV010 [edit]"),
    # Where the decorator puts the handlers, and not one for each of them.
    ("src/app/handlers.py:12: CV022 [edit]", SAME),
    ("src/app/locked_cache.py:13: CV073 [edit]", SAME),
    ("src/app/login_hooks.py:13: CV031 [edit]", SAME),
    ("src/app/login_hooks.py:16: CV031 [edit]", SAME),
    ("src/app/perm_override.py:5: CV026 [edit]", SAME),
    # The method of kwik that the override calls takes the parameter as well.
    ("src/app/perm_override.py:6: CV023 [edit]", SAME),
    # An import that the first run adds moves it.
    ("src/app/query_helpers.py:7: CV039 [edit]", "src/app/query_helpers.py:8: CV039 [edit]"),
    ("src/app/tools/report_cli.py:9: CV021 [review]", SAME),
    ("src/app/tools/report_cli.py:13: CV021 [review]", SAME),
    # These ask to look at what the conversion has made of them, which nothing shows afterwards.
    ("tests/conftest.py:20: CV081 [edit]", ""),
    ("tests/conftest.py:27: CV081 [edit]", ""),
    ("tests/conftest.py:34: CV082 [review]", "tests/conftest.py:35: CV082 [review]"),
]
"""
Each entry of the project, and what the second run says in its place when nobody has corrected anything, or nothing.

Both are written as the command prints them, up to the severity, so that they can be corrected from its output.
"""
FIRST = [first for first, _ in ENTRIES if first]
SECOND = [first if second == SAME else second for first, second in ENTRIES if second]

CHANGES = {
    "src/app/after_commit_queue.py": [
        ("from sqlalchemy.orm import Session\n", "from sqlalchemy.ext.asyncio import AsyncSession\n"),
        ("def __init__(self, session: Session):", "def __init__(self, session: AsyncSession):"),
    ],
    "src/app/api.py": [
        ("def list_newest(", "async def list_newest("),
        ("{shelf_name(session, shelf_id): ", "{await shelf_name(session, shelf_id): "),
        ("def create_book(", "async def create_book("),
        (
            "crud_books.create(obj_in=book, context=context).id",
            "(await crud_books.create(obj_in=book, context=context)).id",
        ),
        ("def rename_later(", "async def rename_later("),
        ("if active_users.", "if await active_users."),
        ("def get_login(", "async def get_login("),
        ("= SqlStore(session).get(", "= await SqlStore(session).get("),
    ],
    "src/app/commands.py": [
        ("def count_books(", "async def count_books("),
        ("= crud_books.get_multi(", "= await crud_books.get_multi("),
    ],
    "src/app/crud_pkg/books.py": [
        ("def create(", "async def create("),
        ("return super().create(", "return await super().create("),
    ],
    "src/app/grants_any.py": [
        ("def grants_for(", "async def grants_for("),
        ("= crud_grants.get_multi(", "= await crud_grants.get_multi("),
    ],
    "src/app/handlers.py": [
        ("def delete_book(", "async def delete_book("),
        ("return crud_books.", "return await crud_books."),
        ("def delete_shelf(", "async def delete_shelf("),
        ("return crud_shelves.", "return await crud_shelves."),
    ],
    "src/app/locked_cache.py": [
        ("from sqlalchemy.orm import Session\n", "from sqlalchemy.ext.asyncio import AsyncSession\n"),
        ("def shelf_name(session: Session,", "async def shelf_name(session: AsyncSession,"),
        ("= session.scalar(", "= await session.scalar("),
    ],
    # The thread and its imports go, and the arguments of ``partial`` stay in their order.
    "src/app/offload.py": [
        ("from functools import partial\n", ""),
        ("import anyio\n", ""),
        ("from sqlalchemy.orm import Session\n", "from sqlalchemy.ext.asyncio import AsyncSession\n"),
        (
            "async def accepts(self, payload: dict[str, str], session: Session)",
            "async def accepts(self, payload: dict[str, str], session: AsyncSession)",
        ),
        (
            "await anyio.to_thread.run_sync(partial(self._check, payload, session))",
            "await self._check(payload, session)",
        ),
        (
            "    def _check(self, payload: dict[str, str], session: Session)",
            "    async def _check(self, payload: dict[str, str], session: AsyncSession)",
        ),
        (
            'session.scalars(select(Book.id).where(Book.title == payload["title"])).all()',
            '(await session.scalars(select(Book.id).where(Book.title == payload["title"]))).all()',
        ),
    ],
    "src/app/perm_override.py": [
        ("def has_permissions(", "async def has_permissions("),
        (
            "super().has_permissions(user=user, permissions=permissions)",
            "(await super().has_permissions(user=user, permissions=permissions))",
        ),
    ],
    # Only what has the session: the helpers get a query, which the entry is about.
    "src/app/query_helpers.py": [
        (
            "from sqlalchemy.orm import Query, Session\n",
            "from sqlalchemy.ext.asyncio import AsyncSession\nfrom sqlalchemy.orm import Query\n",
        ),
        ("def all_books(session: Session)", "def all_books(session: AsyncSession)"),
    ],
    # Only the setting says what the class is, as ``test_the_store_without_its_setting`` shows.
    "src/app/store.py": [
        ("def create(", "async def create("),
        ("self._session.flush()", "await self._session.flush()"),
        ("def get(", "async def get("),
        ("return self._session.get(", "return await self._session.get("),
        ("def revoke(", "async def revoke("),
        ("= self.get(", "= await self.get("),
    ],
    "tests/conftest.py": [
        ("import create_engine\n", "import create_async_engine\n"),
        ("def engine(", "async def engine("),
        ("= create_engine(", "= create_async_engine("),
        (
            "    Base.metadata.create_all(own)\n",
            "    async with own.begin() as conn:\n        await conn.run_sync(Base.metadata.create_all)\n",
        ),
        ("def session(", "async def session("),
        ("with rolled_back_session(", "async with rolled_back_session("),
        ("event.listen(own,", "event.listen(own.sync_session,"),
    ],
}
"""
The files that a conversion changes, each with what becomes something else in it.

What stands on the left is in one place of the file; the rest of it stays as it is.
"""

OF_TABLE = [
    ("def count_shelves(", "async def count_shelves("),
    ("return context.session.scalar(", "return await context.session.scalar("),
]
"""What becomes something else besides in ``app.commands`` when it is in ``async_roots``."""


def sources_of(root: Path) -> dict[str, str]:
    """Return the source of each module of a project, by its path."""
    return {path.relative_to(root).as_posix(): path.read_text(encoding="utf-8") for path in root.rglob("*.py")}


def expected(changes: Mapping[str, list[tuple[str, str]]]) -> dict[str, str]:
    """Return the sources of the project after some changes, each of which stands in one place."""
    found = sources_of(PROJECT)
    for name, pairs in changes.items():
        for before, after in pairs:
            assert found[name].count(before) == 1, (name, before)
            found[name] = found[name].replace(before, after)
    return found


def listed(root: Path, result: ConvertResult) -> list[str]:
    """Return the entries of a conversion as the command prints them, up to the severity."""
    return [
        f"{entry.path.relative_to(root).as_posix()}:{entry.line}: {entry.code} [{entry.severity}]"
        for entry in result.entries
    ]


def places(entries: list[str]) -> list[str]:
    """Return the file and line of each entry."""
    return [entry.partition(": ")[0] for entry in entries]


@pytest.fixture(scope="module")
def root(tmp_path_factory: pytest.TempPathFactory) -> Path:
    """Return a copy of the project, which the conversion of ``first`` is written to."""
    return Path(shutil.copytree(PROJECT, tmp_path_factory.mktemp("hard") / "hard_shapes")).resolve()


@pytest.fixture(scope="module")
def first(root: Path) -> tuple[ConvertResult, Analysis]:
    """Return the conversion of the project and its analysis."""
    result, analysis = convert_analysed(root)
    for path, source in result.sources.items():
        path.write_text(source, encoding="utf-8")
    return result, analysis


def test_the_project_is_converted(root: Path, first: tuple[ConvertResult, Analysis]) -> None:
    """What the tables of the changes do not name stays as it is: what is in ``keep_sync``, and the bound task."""
    result, _ = first
    assert sources_of(root) == expected(CHANGES)
    assert {path.relative_to(root).as_posix() for path in result.sources} == CHANGES.keys()
    for name, source in (sources_of(PROJECT) | sources_of(root)).items():
        compile(source, name, "exec", dont_inherit=True)


def test_the_entries_of_the_project(root: Path, first: tuple[ConvertResult, Analysis]) -> None:
    """All of them, in the order of the source; no place has two."""
    found = listed(root, first[0])
    assert found == FIRST
    assert len(set(places(found))) == len(found)


def test_the_second_run(root: Path, first: tuple[ConvertResult, Analysis]) -> None:
    """It changes nothing, and names again all that the first one asked for."""
    result, analysis = convert_analysed(root)
    assert result.sources == {}
    found = listed(root, result)
    assert found == SECOND
    assert len(set(places(found))) == len(found)
    check_nothing_is_forgotten(first[1], analysis, result, before=first[0])


def test_the_store_without_its_setting(tmp_path: Path) -> None:
    """Nothing else shows that kwik uses the class, nor what its session is."""
    root = Path(shutil.copytree(PROJECT, tmp_path / "hard_shapes")).resolve()
    settings = root / "pyproject.toml"
    lines = settings.read_text(encoding="utf-8").splitlines(keepends=True)
    settings.write_text("".join(line for line in lines if not line.startswith("stores")), encoding="utf-8")
    result, _ = convert_analysed(root)
    changed = {path.relative_to(root).as_posix() for path in result.sources}
    assert CHANGES.keys() - changed == {"src/app/store.py"}


def test_the_functions_of_a_table_in_async_roots(tmp_path: Path) -> None:
    """All of them are converted. The thread that runs them awaits nothing, so the entry of the table stays."""
    root = Path(shutil.copytree(PROJECT, tmp_path / "hard_shapes")).resolve()
    with (root / "pyproject.toml").open("a", encoding="utf-8") as settings:
        settings.write('async_roots = ["app.commands"]\n')
    result, _ = convert_analysed(root)
    name = "src/app/commands.py"
    changed = expected(CHANGES | {name: [*CHANGES[name], *OF_TABLE]})
    assert (
        sources_of(root) | {path.relative_to(root).as_posix(): text for path, text in result.sources.items()} == changed
    )
    assert listed(root, result) == [entry for entry in FIRST if entry != "src/app/commands.py:23: CV021 [edit]"]
    [entry] = [entry for entry in result.entries if entry.path == root / name]
    assert "`app.commands.count_books` and `app.commands.count_shelves` become coroutines" in entry.message
    assert "`app.commands.run_command` runs what is in it in a thread, in line 31" in entry.message


def test_what_the_command_prints(tmp_path: Path, capsys: pytest.CaptureFixture[str]) -> None:
    """Each entry has two lines, the second one with what to do about it, and the summary has the numbers of all."""
    root = shutil.copytree(PROJECT, tmp_path / "hard_shapes")
    assert cli.main(["convert", str(root), "--diff-out", str(tmp_path / "convert.diff")]) == 0
    printed = capsys.readouterr()
    lines = printed.out.splitlines()
    assert [line[: line.index("]") + 1] for line in lines[::2]] == FIRST
    assert all(line.startswith("    fix: ") for line in lines[1::2])
    assert printed.err.splitlines()[0] == (
        "functions_converted=17 awaits_inserted_src=15 cv010=0 conversion_edit_src=13 prepare_edit=1 blocking_edit=1"
        " test_edit=2 review=3 info=0 uncalled=0 not_converted=0 failed_reports=0"
    )
