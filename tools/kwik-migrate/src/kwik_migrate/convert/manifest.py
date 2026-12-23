"""
The kwik 2.0 API table (``data/kwik_2_0.toml``) as objects: what becomes of each name of kwik.

The schema is described in the header comment of the table. Rows are validated on load: a row that does not fit is a
``ValueError`` naming the file and the row. Names are looked up exactly; every alias of a symbol is a key of its own.
"""

from __future__ import annotations

import ast
import tomllib
from dataclasses import dataclass
from functools import cache
from pathlib import Path
from typing import TYPE_CHECKING, Any, Literal

if TYPE_CHECKING:
    from collections.abc import Iterator, Mapping, Sequence

FixtureUse = Literal["value", "await_call", "async_with"]

PACKAGED_TABLE = Path(__file__).resolve().parents[1] / "data" / "kwik_2_0.toml"

KINDS = frozenset({"function", "method", "class", "instance", "attribute", "module", "fixture"})
FATES = frozenset({"coroutine", "unchanged", "renamed", "retyped", "removed", "new"})
SCOPES = frozenset({"function", "class", "module", "package", "session"})

# The keys of the rows of each section, with the type of each value; a list holds strings.
SCHEMAS: dict[str, dict[str, type]] = {
    "symbol": {
        "name": str,
        "kind": str,
        "fate": str,
        "aliases": list,
        "instance_of": str,
        "bases": list,
        "added_params": list,
        "replacement": str,
        "context_manager": bool,
        "blocking": bool,
        "note": str,
    },
    "protocol": {"name": str, "methods": list},
    "fixture": {"name": str, "scope": str, "async": bool, "type": str, "fate": str, "note": str},
    "asyncsession": {"owner": str, "method": str, "awaitable": bool, "context_manager": bool, "hand": bool},
}
OPTIONAL_KEYS: dict[str, dict[str, type]] = {"symbol": {"optional_params": list}, "fixture": {"loads": list}}
"""The keys that a row may leave out."""
TYPE_NAMES = {str: "a string", bool: "a boolean", list: "a list of strings"}

CALLABLE_TYPES = frozenset({"collections.abc.Callable", "typing.Callable"})
AWAITABLE_TYPES = frozenset({"collections.abc.Awaitable", "typing.Awaitable"})
ASYNC_CONTEXT_TYPES = frozenset({"contextlib.AbstractAsyncContextManager", "typing.AsyncContextManager"})
CALLABLE_ARGUMENTS = 2  # Callable[parameters, result]


@dataclass(frozen=True)
class Symbol:
    """A name of kwik and what becomes of it in 2.0."""

    name: str
    kind: str
    fate: str
    aliases: tuple[str, ...]
    instance_of: str
    bases: tuple[str, ...]
    added_params: tuple[str, ...]
    replacement: str
    context_manager: bool
    blocking: bool
    note: str = ""
    optional_params: tuple[str, ...] = ()
    """Those of ``added_params`` that a call may leave out."""


@dataclass(frozen=True)
class FixtureSpec:
    """
    A pytest fixture of kwik.

    ``use`` says what a test does with the value to reach a ``value_type``: nothing (``value``), call and await it
    (``await_call``), or enter it with ``async with`` (``async_with``).
    """

    name: str
    scope: str
    is_async: bool
    type: str
    fate: str
    use: FixtureUse
    value_type: str
    loads: tuple[str, ...] | None = None
    """The relationships that are loaded with what a factory gives, by the path to each; None for any other fixture."""


@dataclass(frozen=True)
class SessionMethod:
    """How a method of ``AsyncSession``, ``AsyncEngine`` or ``AsyncConnection`` is called."""

    awaitable: bool
    context_manager: bool


def _dotted(node: ast.expr) -> str | None:
    if isinstance(node, ast.Name):
        return node.id
    if isinstance(node, ast.Attribute):
        base = _dotted(node.value)
        return None if base is None else f"{base}.{node.attr}"
    return None


def _is_type(node: ast.expr) -> bool:
    match node:
        case ast.Constant(value=value):
            return value is None or value is Ellipsis
        case ast.Subscript(value=base, slice=argument):
            return _dotted(base) is not None and _is_type(argument)
        case ast.Tuple(elts=items) | ast.List(elts=items):
            return all(_is_type(item) for item in items)
        case ast.BinOp(left=left, op=ast.BitOr(), right=right):
            return _is_type(left) and _is_type(right)
        case _:
            return _dotted(node) is not None


def _fixture_use(annotation: str, where: str) -> tuple[FixtureUse, str]:
    """Return how the value of a fixture of type ``annotation`` is used, and the type that use gives."""
    error = f"{where}: cannot read the type {annotation!r}"
    try:
        node = ast.parse(annotation, mode="eval").body
    except SyntaxError as exc:
        raise ValueError(error) from exc
    if not _is_type(node):
        raise ValueError(error)
    if isinstance(node, ast.Subscript):
        base, argument = _dotted(node.value), node.slice
        if base in ASYNC_CONTEXT_TYPES:
            return "async_with", ast.unparse(argument)
        if base in CALLABLE_TYPES:
            if not isinstance(argument, ast.Tuple) or len(argument.elts) != CALLABLE_ARGUMENTS:
                raise ValueError(error)
            result = argument.elts[1]
            if isinstance(result, ast.Subscript) and _dotted(result.value) in AWAITABLE_TYPES:
                return "await_call", ast.unparse(result.slice)
    return "value", annotation


def _read(path: Path) -> dict[str, Any]:
    try:
        return tomllib.loads(path.read_text(encoding="utf-8"))
    except (OSError, ValueError) as exc:
        msg = f"{path}: cannot read the manifest: {exc}"
        raise ValueError(msg) from exc


def _check_row(row: Mapping[str, Any], section: str, where: str) -> None:
    required = SCHEMAS[section]
    schema = required | {key: type_ for key, type_ in OPTIONAL_KEYS.get(section, {}).items() if key in row}
    for problem, keys in (("missing", required.keys() - row.keys()), ("unknown", row.keys() - schema.keys())):
        if keys:
            msg = f"{where}: {problem} key(s): {', '.join(sorted(keys))}"
            raise ValueError(msg)
    for key, expected in schema.items():
        value = row[key]
        if not isinstance(value, expected) or (expected is list and not all(isinstance(item, str) for item in value)):
            msg = f"{where}: {key!r} must be {TYPE_NAMES[expected]}"
            raise ValueError(msg)


def _rows(table: Mapping[str, Any], section: str, path: Path) -> Iterator[tuple[str, dict[str, Any]]]:
    """Yield the validated rows of a section, each with the text that names it in an error."""
    rows = table.get(section, [])
    if not isinstance(rows, list) or not all(isinstance(row, dict) for row in rows):
        msg = f"{path}: {section} must be an array of tables, [[{section}]]"
        raise ValueError(msg)
    for number, row in enumerate(rows, start=1):
        label = f"{row.get('owner')}.{row.get('method')}" if section == "asyncsession" else row.get("name")
        where = f"{path}: [[{section}]] row {number} ({label})"
        _check_row(row, section, where)
        yield where, row


def _check_choice(value: str, choices: frozenset[str], key: str, where: str) -> None:
    if value not in choices:
        msg = f"{where}: unknown {key} {value!r}"
        raise ValueError(msg)


def _add[Key](entries: dict[Key, Any], key: Key, value: object, where: str) -> None:
    if key in entries:
        msg = f"{where}: duplicate name {key!r}"
        raise ValueError(msg)
    entries[key] = value


def _add_symbols(symbols: dict[str, Symbol], table: Mapping[str, Any], path: Path) -> None:
    for where, row in _rows(table, "symbol", path):
        _check_choice(row["kind"], KINDS, "kind", where)
        _check_choice(row["fate"], FATES, "fate", where)
        for name in row.get("optional_params", ()):
            _check_choice(name, frozenset(row["added_params"]), "added parameter", where)
        symbol = Symbol(**{key: tuple(value) if isinstance(value, list) else value for key, value in row.items()})
        for name in (symbol.name, *symbol.aliases):
            _add(symbols, name, symbol, where)


@dataclass(frozen=True)
class Manifest:
    """The rows of the API table, and of the overlay files that extend it."""

    symbols: dict[str, Symbol]
    """Every symbol, under its name and under each of its aliases."""
    protocols: dict[str, tuple[str, ...]]
    """The methods that become coroutines, of each protocol an application implements."""
    fixtures: dict[str, FixtureSpec]
    session_methods: dict[tuple[str, str], SessionMethod]
    """The methods of SQLAlchemy's async classes, by class name and method name."""

    @classmethod
    def load(cls, path: Path | None = None, *, overlays: Sequence[Path] = ()) -> Manifest:
        """
        Read the table at ``path`` (the packaged one by default), then the ``[[symbol]]`` rows of each overlay file.

        Raises:
            ValueError: If a file cannot be read, a row does not fit the schema, or a name or alias is given twice.

        """
        table = _packaged() if path is None else cls._of(path)
        symbols = dict(table.symbols)
        for overlay in overlays:
            extra = _read(overlay)
            if extra.keys() - {"symbol"}:
                msg = f"{overlay}: an overlay holds only [[symbol]] rows"
                raise ValueError(msg)
            _add_symbols(symbols, extra, overlay)
        return cls(symbols, dict(table.protocols), dict(table.fixtures), dict(table.session_methods))

    @classmethod
    def _of(cls, path: Path) -> Manifest:
        """Read the table at ``path``."""
        table = _read(path)
        if unknown := table.keys() - SCHEMAS.keys():
            msg = f"{path}: unknown section(s): {', '.join(sorted(unknown))}"
            raise ValueError(msg)

        symbols: dict[str, Symbol] = {}
        _add_symbols(symbols, table, path)

        protocols: dict[str, tuple[str, ...]] = {}
        for where, row in _rows(table, "protocol", path):
            _add(protocols, row["name"], tuple(row["methods"]), where)

        fixtures: dict[str, FixtureSpec] = {}
        for where, row in _rows(table, "fixture", path):
            _check_choice(row["scope"], SCOPES, "scope", where)
            _check_choice(row["fate"], FATES, "fate", where)
            use, value_type = _fixture_use(row["type"], where)
            loads = tuple(row["loads"]) if "loads" in row else None
            spec = FixtureSpec(
                row["name"], row["scope"], row["async"], row["type"], row["fate"], use, value_type, loads
            )
            _add(fixtures, spec.name, spec, where)

        session_methods: dict[tuple[str, str], SessionMethod] = {}
        for where, row in _rows(table, "asyncsession", path):
            method = SessionMethod(row["awaitable"], row["context_manager"])
            _add(session_methods, (row["owner"], row["method"]), method, where)

        return cls(symbols, protocols, fixtures, session_methods)

    def is_coroutine(self, name: str) -> bool:
        """Return whether ``name`` is a function or method that is a coroutine in 2.0, also a method of a protocol."""
        symbol = self.symbols.get(name)
        if symbol is None:
            owner, _, method = name.rpartition(".")
            return method in self.protocols.get(owner, ())
        return symbol.fate == "coroutine"

    def class_of_instance(self, name: str) -> str | None:
        """Return the class of the module-level instance ``name``, or None when ``name`` is not one."""
        symbol = self.symbols.get(name)
        return None if symbol is None else symbol.instance_of or None

    def added_params(self, name: str) -> tuple[str, ...]:
        """Return the parameters 2.0 adds to ``name``."""
        symbol = self.symbols.get(name)
        return () if symbol is None else symbol.added_params

    def is_blocking(self, name: str) -> bool:
        """Return whether calling ``name`` blocks the calling thread."""
        symbol = self.symbols.get(name)
        return symbol is not None and symbol.blocking


@cache
def _packaged() -> Manifest:
    """Return the packaged table, which is read once: ``Manifest.load`` copies its sections, and rows cannot change."""
    return Manifest._of(PACKAGED_TABLE)  # noqa: SLF001
