"""
The functions that cannot become coroutines by what they are: something that does not await calls them.

What they call is converted all the same; the call is then reported, because no ``await`` can be written there.
"""

from __future__ import annotations

from typing import TYPE_CHECKING

import libcst

from kwik_migrate.convert import names
from kwik_migrate.convert.decorators import inner_functions
from kwik_migrate.convert.inference import PROPERTIES, argument, is_accessor
from kwik_migrate.convert.roots import DEPENDENCY, FIXTURE
from kwik_migrate.convert.symbols import FunctionInfo

if TYPE_CHECKING:
    from collections.abc import Callable

    from kwik_migrate.convert.calls import ValueReference
    from kwik_migrate.convert.roots import Roots
    from kwik_migrate.convert.scopes import Scope
    from kwik_migrate.convert.symbols import SymbolIndex

SPECIAL_METHOD = "special method that Python calls without awaiting it"
PROPERTY = "property"
VALIDATOR = "function that Pydantic calls"
SQLALCHEMY = "function that SQLAlchemy calls"
EVENT_HANDLER = "event handler of SQLAlchemy"
CACHED = "function whose result a cache keeps"
GENERATOR = "generator that is neither a dependency nor a fixture"
DELEGATING = "generator with `yield from` or a returned value, which an async one cannot have"
VARIANT = "sync variant of a function that is also defined as async"
WRAPPER = "wrapper of a decorator, which may be around functions that stay sync too"
CALLBACK = "callback that is called without being awaited"
RUN_SYNC = "function run by `run_sync`"
BRIDGED = "function run by the bridge of kwik"

AWAITABLE_METHODS = frozenset({"__call__", "__aenter__", "__aexit__", "__anext__"})
"""The special methods that may be coroutines."""

WITH_SYNC_SESSION = frozenset({RUN_SYNC, EVENT_HANDLER})
"""The reasons of the functions that SQLAlchemy calls with the sync session inside an async one."""


def find_sync_only(symbols: SymbolIndex, roots: Roots, is_ignored: Callable[[str, str], bool]) -> dict[str, str]:
    """
    Return the functions that stay sync because of what they are, each with the reason.

    ``is_ignored`` tells whether what a module does with a function says nothing of it.
    """
    found: dict[str, str] = {}
    variants = _variants(symbols)
    for edge in roots.graph.edges:
        if edge.kind == "run_sync" and not is_ignored(edge.module, edge.callee):
            found[edge.callee] = RUN_SYNC
    for info in symbols.function_of.values():
        reason = _by_definition(info, symbols, roots) or (VARIANT if info.name in variants else None)
        if reason is not None:
            found.setdefault(info.name, reason)
    for reference in roots.graph.references:
        reason = consumer_of(reference, symbols)
        is_async = symbols.functions[reference.function].is_async
        if reason is None or is_async or is_ignored(reference.module, reference.function):
            continue
        if reason == EVENT_HANDLER:  # it is given the sync session, whatever else is done with it
            found[reference.function] = reason
        found.setdefault(reference.function, reason)
    for name in {name for others in roots.graph.wrappers.values() for name in others}:
        info = symbols.functions[name]
        if not info.is_async and symbols.raw_functions[info.scope].enclosing.kind == "function":
            found.setdefault(name, WRAPPER)
    return dict(sorted(found.items()))


def consumer_of(reference: ValueReference, symbols: SymbolIndex) -> str | None:
    """Return the reason a function stays sync when it is given to what is known to call it without awaiting it."""
    call = reference.receiver
    if call is None:
        return None
    name = symbols.resolve(call.func, symbols.scope_named(reference.holder, reference.module)) or ""
    if name == names.EVENT_LISTEN:
        return EVENT_HANDLER
    if name == names.BRIDGE_CALL:
        return BRIDGED if argument(call, 1) in {reference.node, reference.call} - {None} else None
    if name in names.EVENT_QUERIES:
        return None
    method = call.func.attr.value if isinstance(call.func, libcst.Attribute) else ""
    if name in names.SYNC_CONSUMERS or method in names.SYNC_CONSUMER_METHODS:
        return CALLBACK
    return CALLBACK if name.startswith(names.SYNC_CONSUMER_PACKAGES) and method != names.RUN_SYNC else None


def is_run_in_thread(reference: ValueReference, symbols: SymbolIndex) -> bool:
    """Tell whether what a function is given to calls it in another thread."""
    call = reference.receiver
    if call is None:
        return False
    name = symbols.resolve(call.func, symbols.scope_named(reference.holder, reference.module))
    method = call.func.attr.value if isinstance(call.func, libcst.Attribute) else ""
    return name in names.THREAD_CONSUMERS or method in names.THREAD_CONSUMER_METHODS


def _by_definition(info: FunctionInfo, symbols: SymbolIndex, roots: Roots) -> str | None:
    """Return the reason that the definition of a function gives."""
    if info.is_async:
        return None
    name = info.node.name.value
    is_special = name.startswith("__") and name.endswith("__") and name not in AWAITABLE_METHODS
    if is_special and (info.class_name is not None or info.scope.parent is symbols.module_scopes[info.module]):
        return SPECIAL_METHOD
    if not PROPERTIES.isdisjoint(info.decorators) or is_accessor(info.node):
        return PROPERTY
    if names.EVENT_DECORATOR in info.decorators:
        return EVENT_HANDLER
    for package, reason in (("pydantic.", VALIDATOR), ("sqlalchemy.", SQLALCHEMY)):
        if any(name.startswith(package) and name not in names.COROUTINE_DECORATORS for name in info.decorators):
            return reason
    reason = _of_generator(info, symbols, roots) if info.is_generator else None
    return reason if names.CACHES.isdisjoint(info.decorators) else CACHED


def _of_generator(info: FunctionInfo, symbols: SymbolIndex, roots: Roots) -> str | None:
    if {DEPENDENCY, FIXTURE}.isdisjoint(roots.async_reasons.get(info.name, ())):
        return GENERATOR
    delegates = _Delegates()
    info.node.body.visit(delegates)
    return DELEGATING if delegates.found or symbols.raw_functions[info.scope].returned else None


class _Delegates(libcst.CSTVisitor):
    """Looks for ``yield from`` in the body of a function."""

    def __init__(self) -> None:
        super().__init__()
        self.found = False

    def visit_FunctionDef(self, node: libcst.FunctionDef) -> bool:  # noqa: ARG002
        return False

    def visit_From(self, node: libcst.From) -> None:  # noqa: ARG002
        self.found = True


def _variants(symbols: SymbolIndex) -> set[str]:
    """
    Return the sync functions that have an async twin: one of the same name, or one that the same function defines.

    A decorator for sync and async functions defines one of each, and returns either.
    """
    found: set[str] = set()
    for name, infos in symbols.redefinitions.items():
        if len({info.is_async for info in infos if isinstance(info, FunctionInfo)}) > 1:
            found.add(name)
    inner: dict[Scope, list[bool]] = {}
    for raw in symbols.raw_functions.values():
        inner.setdefault(raw.enclosing, []).append(raw.node.asynchronous is not None)
    for scope, kinds in inner.items():
        if scope.kind != "function" or len(set(kinds)) == 1:
            continue
        outer = symbols.raw_functions[scope]
        for value in outer.returned:
            given = inner_functions(value, outer, symbols)
            found.update(raw.name for raw in given if raw.node.asynchronous is None)
    return found


def find_excluded(symbols: SymbolIndex) -> frozenset[str]:
    """Return the functions that work on a sync connection of SQLAlchemy, by a parameter: those of migrations."""
    return frozenset(
        info.name
        for info in symbols.function_of.values()
        if any(names.CONNECTION in {parameter.annotation, parameter.type} for parameter in info.parameters)
    )
