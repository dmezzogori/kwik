"""Shared helpers for the convert tests."""

import json
from pathlib import Path

import pytest
from kwik_migrate.convert.config import Config
from kwik_migrate.convert.manifest import Manifest
from kwik_migrate.convert.symbols import SymbolIndex
from kwik_migrate.index import ProjectIndex

FIXTURES = Path(__file__).resolve().parents[1] / "fixtures"


def symbol_row(name: str, **changes: object) -> str:
    """Return the TOML of a ``[[symbol]]`` row: a coroutine function, with the given keys changed; None drops a key."""
    row: dict[str, object] = {
        "name": name,
        "kind": "function",
        "fate": "coroutine",
        "aliases": [],
        "instance_of": "",
        "bases": [],
        "added_params": [],
        "replacement": "",
        "context_manager": False,
        "blocking": False,
        "note": "",
    } | changes
    # JSON writes the strings, booleans and string lists of a row the way TOML does.
    lines = [f"{key} = {json.dumps(value)}" for key, value in row.items() if value is not None]
    return "\n".join(["[[symbol]]", *lines, ""])


def build(path: Path) -> SymbolIndex:
    """Return the symbols of the project at ``path``: its sources, and its tests when it has some."""
    config = Config.load(path)
    sources = path / "src" if (path / "src").is_dir() else path
    paths = [sources, *(p for p in [path / config.tests_path] if p.is_dir())]
    index = ProjectIndex.build(paths, root=path, exclude=config.exclude)
    assert index.parse_errors == []
    return SymbolIndex.build(index, Manifest.load(overlays=config.manifest_overlays))


@pytest.fixture
def convert_index() -> Path:
    """Return the fixture project with a package of CRUD objects, a store, a service and a keep-sync module."""
    return FIXTURES / "convert_index"
