"""
A module written in a test, with the usual imports, what its analysis says of its code, and its conversion.

A project that is analysed here is converted by the core of the rewriting and the split of the tasks, which do what the
tables say and nothing else: a second analysis finds nothing left to change in any of them.
"""

import importlib
import shutil
import sys
import tempfile
from collections.abc import Iterator
from contextlib import contextmanager
from dataclasses import dataclass
from pathlib import Path
from types import ModuleType
from typing import Self
from unittest.mock import patch

import fastapi  # noqa: F401 - what a converted module imports stays loaded between two of them
import sqlalchemy.event
import sqlalchemy.orm  # noqa: F401
from kwik_migrate.convert.analysis import Analysis, CallSite
from kwik_migrate.convert.celery import CeleryTasks
from kwik_migrate.convert.config import Config
from kwik_migrate.convert.manifest import Manifest
from kwik_migrate.convert.pipeline import ConvertResult, convert
from kwik_migrate.convert.rewrite_core import CoreRewrites
from kwik_migrate.convert.transform import ModuleTransformer
from kwik_migrate.report import Entry

from tests.conftest import write

from .conftest import analyse_, check_invariants, project, write_files

HEADER = (
    "import asyncio\nimport functools\nfrom contextlib import contextmanager\nfrom functools import partial\n"
    "import anyio\nimport sqlalchemy\nfrom fastapi import APIRouter, Depends\n"
    "from kwik.crud import Context, crud_users\nfrom kwik.database import (\n"
    "    create_engine, create_session, create_session_factory, session_scope\n)\n"
    "from kwik.testing.fixtures import rolled_back_session\n"
    "from pydantic import BaseModel, field_validator\nfrom sqlalchemy import event\n"
    "from sqlalchemy.orm import Session\nfrom vendor import Hook, made, wrap\n"
    "router = APIRouter()\neng = sqlalchemy.create_engine('x')\n"
)
KWIK = "crud_users.get(entity_id=1, context=None)"
LOAD = f"def load():\n    return {KWIK}\n"
READ = "def read(session: Session):\n    return session.scalar(1)\n"
ROUTE = "@router.get('/')\ndef route(session: Session, ctx: Context):\n    "


def source_analysis(tmp_path: Path, source: str, **files: str) -> Analysis:
    """Analyse a module ``app.m`` with the usual imports before ``source``; ``app.kept`` stays sync."""
    write(tmp_path / "pyproject.toml", '[tool.kwik-migrate]\nkeep_sync = ["app.kept"]\n')
    others = {f"src/app/{name}.py": HEADER + text for name, text in files.items()}
    a = analyse_(tmp_path, project(tmp_path, {"src/app/m.py": HEADER + source, **others}))
    check_invariants(a)
    assert_nothing_left(a)
    return a


EDITS = (
    *("to_async", "await_sites", "enter_sites", "factory_sites", "loop_sites", "offload_sites"),
    *("retyped_functions", "retyped_attributes", "retyped_elsewhere"),
)
"""The tables of an analysis that change the source."""


def edits(analysis: Analysis) -> dict[str, object]:
    """Return the tables that change something, by name."""
    return {name: table for name in EDITS if (table := getattr(analysis, name))}


def converted_sources(analysis: Analysis) -> dict[Path, str]:
    """Return the new source of each module that changes by what the tables of an analysis say, by its path."""
    facts, found = analysis.facts, {}
    for module in facts.symbols.index.iter_modules():
        transformer = ModuleTransformer(analysis, facts.manifest, facts.config, module, [CoreRewrites, CeleryTasks])
        source = transformer.rewrite()
        if source != module.code:
            compile(source, module.name, "exec", dont_inherit=True)
            found[module.path] = source
    return found


def copy_converted(analysis: Analysis, directory: Path) -> Path:
    """Write the converted project below a directory, and return its root."""
    root = analysis.facts.config.root
    target = Path(shutil.copytree(root, directory / root.name))
    for path, source in converted_sources(analysis).items():
        (target / path.resolve().relative_to(root.resolve())).write_text(source, encoding="utf-8")
    return target


def assert_nothing_left(analysis: Analysis) -> None:
    """Assert that the conversion of a converted project changes nothing."""
    with tempfile.TemporaryDirectory() as directory:
        left = edits(analyse_(copy_converted(analysis, Path(directory))))
    assert left == {}, left


def text_at(analysis: Analysis, site: CallSite) -> str:
    """Return the code at a place, which is on one line."""
    code = analysis.facts.symbols.index.modules[site.module].wrapper.module.code
    return code.splitlines()[site.line - 1][site.column : site.end_column]


def awaited(analysis: Analysis) -> list[str]:
    """Return the code of the calls that get an ``await``."""
    return [text_at(analysis, site) for site in analysis.await_sites]


def blocked(analysis: Analysis) -> list[tuple[str, str | None]]:
    """Return the code of what is not awaited, each with the code of its finding."""
    return [(text_at(analysis, item.site), item.code) for item in analysis.blocked]


def codes(analysis: Analysis) -> list[str]:
    """Return the codes of the entries."""
    return [entry.code for entry in analysis.entries]


def names(analysis: Analysis) -> set[str]:
    """Return the converted functions, without the module they are in."""
    return {name.split(".", 2)[2] for name in analysis.to_async}


@dataclass(frozen=True)
class Project:
    """A converted project: the text of its files, changed or not, and the entries of the first run."""

    files: dict[str, str]
    entries: list[Entry]
    result: ConvertResult

    @property
    def codes(self) -> list[str]:
        """Return the codes of the entries."""
        return [entry.code for entry in self.entries]


def convert_files(tmp_path: Path, files: dict[str, str]) -> Project:
    """
    Write ``files``, whose module ``app.m`` is async, and convert them, as the command would.

    The result is written back and converted again, which must change nothing, and which gives no code that the first
    run did not. A call that nothing awaits has another one then, since its function is a coroutine function already.
    What is left of an entry that says several things of a fixture has one of its own.
    """
    write_files(tmp_path, {"pyproject.toml": '[tool.kwik-migrate]\nasync_roots = ["app.m"]\n'} | files)
    config = Config.load(tmp_path)
    manifest = Manifest.load(overlays=config.manifest_overlays)
    result = convert(tmp_path, config, manifest)
    for path, source in result.sources.items():
        path.write_bytes(source.encode(result.encodings[path]))
    assert not any("was not converted" in entry.message for entry in result.entries)
    again = convert(tmp_path, config, manifest)
    assert again.sources == {}
    codes = {entry.code for entry in result.entries}
    is_dropped = not codes.isdisjoint({"CV011", "CV022", "CV030", "CV034", "CV051", "CV054"})
    is_joined = any("kwik_schema" in (entry.fix or "") for entry in result.entries)
    more = {"CV010"} if is_dropped else set()
    assert {entry.code for entry in again.entries} <= codes | more | ({"CV083"} if is_joined else set())
    texts = {tmp_path / name: text for name, text in files.items() if name.endswith(".py")} | result.sources
    return Project(
        {path.relative_to(tmp_path).as_posix(): text for path, text in texts.items()}, result.entries, result
    )


def convert_module(tmp_path: Path, source: str, **files: str) -> str:
    """Return the new source of ``app.m``, which has no imports but its own, in a project with other modules."""
    others = {f"src/app/{name}.py": text for name, text in files.items()}
    return convert_files(tmp_path, {"src/app/m.py": source} | others).files["src/app/m.py"]


# -- what a converted module runs with -------------------------------------------------------------------------


class AsyncStandIn:
    """What a factory of kwik 2.0 gives: a session that is awaited and entered as an async one, and keeps a log."""

    def __init__(self, *_: object, **__: object) -> None:
        """Start without any call."""
        self.log: list[str] = []

    async def commit(self) -> None:
        """Note the call."""
        self.log.append("commit")

    async def __aenter__(self) -> Self:
        """Give the session."""
        self.log.append("enter")
        return self

    async def __aexit__(self, *_: object) -> None:
        """Note the end."""
        self.log.append("exit")


class SyncStandIn:
    """What a factory of kwik 1.x gives."""

    def __init__(self, *_: object, **__: object) -> None:
        """Take anything."""

    def commit(self) -> None:
        """Do nothing."""

    def __enter__(self) -> Self:
        """Give the session."""
        return self

    def __exit__(self, *_: object) -> None:
        """Do nothing."""


class _StandIn(ModuleType):
    """A module that has every name: sessions for those that start with ``create``, a class for the others."""

    __path__: tuple[str, ...] = ()

    def __getattr__(self, name: str) -> object:
        """Make a name the first time that it is read."""
        if name.startswith("__"):
            raise AttributeError(name)
        made = AsyncStandIn if name.startswith("create_async") else SyncStandIn
        value = made if name.startswith("create_") else type(name, (), {"__init__": lambda *_, **__: None})
        setattr(self, name, value)
        return value


STAND_INS = (
    *("kwik", "kwik.crud", "kwik.database", "kwik.dependencies", "kwik.new", "kwik.old"),
    *("sqlalchemy.ext.asyncio", "vendor"),
)
"""The last but one needs a library that the tool has no use for."""


@contextmanager
def imported(root: Path, name: str = "app.m") -> Iterator[ModuleType]:
    """Import a module of the project at ``root`` as Python does, with stand-ins for kwik and others while it runs."""
    stand_ins = {one: _StandIn(one) for one in STAND_INS}
    for one, module in stand_ins.items():
        package, _, last = one.rpartition(".")
        if package in stand_ins:
            setattr(stand_ins[package], last, module)
    with patch.dict(sys.modules, stand_ins), patch.object(sys, "path", [str(root / "src"), *sys.path]):
        importlib.invalidate_caches()
        yield importlib.import_module(name)
