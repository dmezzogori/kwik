"""Shared helpers for the convert tests."""

import json
import shutil
import tempfile
from pathlib import Path
from typing import override

import libcst
import pytest
from kwik_migrate.convert.config import Config
from kwik_migrate.convert.manifest import Manifest
from kwik_migrate.convert.resolve import Resolved, Unresolved, resolve_call
from kwik_migrate.convert.roots import Roots, find_roots
from kwik_migrate.convert.symbols import SymbolIndex
from kwik_migrate.index import ProjectIndex

from tests.conftest import write

FIXTURES = Path(__file__).resolve().parents[1] / "fixtures"
PROBE_HEADER = (
    "from kwik.crud import crud_users\n"
    "from kwik.crud import crud_users as cu\n"
    "from kwik.database import create_session\n"
    "from app import crud\n"
)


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
    manifest = Manifest.load(overlays=config.manifest_overlays)
    return SymbolIndex.build(index, manifest, tests_path=config.tests_path)


def project(tmp_path: Path, files: dict[str, str]) -> SymbolIndex:
    """Write ``files`` (the packages below ``src`` get an empty ``__init__.py``) and return their symbols."""
    for name, text in files.items():
        path = write(tmp_path / name, text)
        for parent in path.relative_to(tmp_path).parents:
            if parent.parts[:1] == ("src",) and len(parent.parts) > 1 and f"{parent}/__init__.py" not in files:
                (tmp_path / parent / "__init__.py").touch()
    return build(tmp_path)


class _Calls(libcst.CSTVisitor):
    def __init__(self) -> None:
        super().__init__()
        self.found: list[libcst.Call] = []

    @override
    def visit_FunctionDef(self, node: libcst.FunctionDef) -> bool:
        return False

    @override
    def leave_Call(self, original_node: libcst.Call) -> None:
        self.found.append(original_node)


def calls_in(node: libcst.CSTNode) -> list[libcst.Call]:
    """Return the calls of ``node`` in the order they end, without those of the functions in it."""
    calls = _Calls()
    node.visit(calls)
    return calls.found


def last_call(node: libcst.CSTNode) -> libcst.Call:
    """Return the call of ``node`` that ends last, the outer one of a chain."""
    return calls_in(node)[-1]


def resolve_in(symbols: SymbolIndex, function: str, snippet: str | None = None) -> Resolved | Unresolved:
    """Resolve the call ``snippet`` as if it were in ``function``, or the last call of ``function``."""
    info = symbols.functions[function]
    call = last_call(info.node.body if snippet is None else libcst.parse_expression(snippet))
    return resolve_call(call, module=info.module, function=info, symbols=symbols, manifest=symbols.manifest)


def resolve_snippet(path: Path, snippet: str, where: str | None) -> Resolved | Unresolved:
    """Resolve ``snippet`` in the function ``where`` of a copy of a project; without it, in a function of its own."""
    with tempfile.TemporaryDirectory() as directory:
        root = Path(shutil.copytree(path, Path(directory) / path.name))
        if where is not None:
            return resolve_in(build(root), where, snippet)
        body = "".join(f"    {line}\n" for line in snippet.splitlines())
        write(root / "src/app/_probe.py", f"{PROBE_HEADER}def probe(ctx, context, engine, handler):\n{body}")
        return resolve_in(build(root), "app._probe.probe")


@pytest.fixture
def convert_index() -> Path:
    """Return the fixture project with a package of CRUD objects, a store, a service and a keep-sync module."""
    return FIXTURES / "convert_index"


@pytest.fixture
def convert_roots() -> Path:
    """Return the fixture project with one function for each way the event loop or sync code reaches an application."""
    return FIXTURES / "convert_roots"


def roots_of(path: Path, symbols: SymbolIndex | None = None) -> Roots:
    """Return the roots of the project at ``path``."""
    symbols = build(path) if symbols is None else symbols
    return find_roots(symbols, Config.load(path), symbols.manifest)
