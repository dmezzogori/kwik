"""A module written in a test, with the usual imports, what its analysis says of its code, and its conversion."""

from dataclasses import dataclass
from pathlib import Path

from kwik_migrate.convert.analysis import Analysis, CallSite
from kwik_migrate.convert.config import Config
from kwik_migrate.convert.manifest import Manifest
from kwik_migrate.convert.pipeline import ConvertResult, convert
from kwik_migrate.report import Entry

from tests.conftest import write

from .conftest import analyse_, check_invariants, project, write_files
from .rewriting import assert_nothing_left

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

    The result is written back and converted again, which must change nothing.
    """
    write_files(tmp_path, {"pyproject.toml": '[tool.kwik-migrate]\nasync_roots = ["app.m"]\n'} | files)
    config = Config.load(tmp_path)
    manifest = Manifest.load(overlays=config.manifest_overlays)
    result = convert(tmp_path, config, manifest)
    for path, source in result.sources.items():
        path.write_bytes(source.encode(result.encodings[path]))
    again = convert(tmp_path, config, manifest)
    assert again.sources == {}
    assert {entry.code for entry in again.entries} <= {entry.code for entry in result.entries}
    texts = {tmp_path / name: text for name, text in files.items() if name.endswith(".py")} | result.sources
    return Project(
        {path.relative_to(tmp_path).as_posix(): text for path, text in texts.items()}, result.entries, result
    )


def convert_module(tmp_path: Path, source: str, **files: str) -> str:
    """Return the new source of ``app.m``, which has no imports but its own, in a project with other modules."""
    others = {f"src/app/{name}.py": text for name, text in files.items()}
    return convert_files(tmp_path, {"src/app/m.py": source} | others).files["src/app/m.py"]
