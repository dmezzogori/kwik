"""
The functions that cannot become coroutines by what they are: something that does not await calls them.

What they call is converted all the same; the call is then reported, because no ``await`` can be written there.
"""

from __future__ import annotations

from typing import TYPE_CHECKING

import libcst

from kwik_migrate.convert import names
from kwik_migrate.convert.calls import is_finalizer
from kwik_migrate.convert.decorators import Decorators, inner_functions
from kwik_migrate.convert.inference import PROPERTIES, argument, is_accessor
from kwik_migrate.convert.references import References
from kwik_migrate.convert.registries import Registries
from kwik_migrate.convert.roots import DEPENDENCY, FIXTURE
from kwik_migrate.convert.symbols import FunctionInfo

if TYPE_CHECKING:
    from collections.abc import Callable, Collection, Iterator

    from kwik_migrate.convert.calls import CallGraph, ValueReference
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
MANAGED = "fixture that gives a plain context manager"
DELEGATING = "generator with `yield from` or a returned value, which an async one cannot have"
VARIANT = "sync variant of a function that is also defined as async"
WRAPPER = "wrapper of a decorator, which may be around functions that stay sync too"
CALLBACK = "callback that is called without being awaited"
FINALIZER = "finalizer, which pytest calls without awaiting it"
RUN_SYNC = "function run by `run_sync`"
BRIDGED = "function run by the bridge of kwik"
CALLED = frozenset({CALLBACK, FINALIZER})
"""The reasons of the functions that are called where they are given away, with what they have from there."""
STORE_FACTORY = "factory of a store of auth sessions, which 2.0 refuses as a coroutine function"
ENGINE_CALLBACK = "callback of `on_engine_created`, which 2.0 refuses as a coroutine function"

GIVEN_TO = {
    names.EVENT_LISTEN: EVENT_HANDLER,
    names.EVENT_DECORATOR: EVENT_HANDLER,
    names.ON_ENGINE: ENGINE_CALLBACK,
}
"""What a function is that one of these is given, or is written on."""

DEFAULT = "default"
"""The argument that those who call the functions they are given keep, or give back, without calling it."""

AWAITABLE_METHODS = frozenset({"__call__", "__aenter__", "__aexit__", "__anext__"})
"""The special methods that may be coroutines."""

WITH_SYNC_SESSION = frozenset({RUN_SYNC, EVENT_HANDLER})
"""The reasons of the functions that SQLAlchemy calls with the sync session inside an async one."""


def find_listening(
    symbols: SymbolIndex, graph: CallGraph, is_ignored: Callable[[str, str], bool]
) -> dict[str, set[libcst.CSTNode]]:
    """
    Return the functions that one of the project gives to ``event.listen``, each with the calls of it.

    That is what a decorator such as ``@on_commit`` does with the function it is written on, or ``install(handler)``.
    ``is_ignored`` is that of ``find_sync_only``.
    """
    calls = {
        arg.value: site.node
        for site in graph.code.calls
        if symbols.resolve(site.node.func, site.scope) == names.EVENT_LISTEN and site.scope.kind == "function"
        for arg in site.node.args
    }
    found: dict[str, set[libcst.CSTNode]] = {}
    if not calls:
        return found
    references = References(symbols, graph)
    registries = Registries(symbols, Decorators(symbols, graph.code), references.runs)
    places = [(info.name, place) for _, info in graph.code.decorators for place in registries.places_of(info.name)]
    for reference in graph.references:
        given = references.receiving(reference)
        places += [(reference.function, place) for one in given for place in registries.find(*one)]
    for name, place in places:
        if place.node in calls and not is_ignored(place.scope.module, name):
            found.setdefault(name, set()).add(calls[place.node])
    return found


def find_sync_only(
    symbols: SymbolIndex, roots: Roots, is_ignored: Callable[[str, str], bool], listening: Collection[str] = ()
) -> dict[str, str]:
    """
    Return the functions that stay sync because of what they are, each with the reason.

    ``is_ignored`` tells whether what a module does with a function says nothing of it. Those ``listening`` get the
    events of SQLAlchemy.
    """
    found = {name: EVENT_HANDLER for name in listening if not symbols.functions[name].is_async}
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
    makers = {name for module, name in _store_factories(symbols, roots) if not is_ignored(module, name)}
    found |= {name: STORE_FACTORY for name in makers if not symbols.functions[name].is_async}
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
    name = symbols.resolve(call.func, symbols.scope_named(reference.holder, reference.module, reference.span)) or ""
    if name in GIVEN_TO:
        return GIVEN_TO[name]
    if name == names.BRIDGE_CALL:
        return BRIDGED if argument(call, 1) in {reference.node, reference.call} - {None} else None
    is_default = any(
        arg.value in {reference.node, reference.call} and arg.keyword is not None and arg.keyword.value == DEFAULT
        for arg in call.args
    )
    if name in names.EVENT_QUERIES or is_default:
        return None
    method = call.func.attr.value if isinstance(call.func, libcst.Attribute) else ""
    if method == names.FINALIZER:
        return FINALIZER
    is_consumer = name in names.SYNC_CONSUMERS or method in names.SYNC_CONSUMER_METHODS
    is_of_library = name.startswith(names.SYNC_CONSUMER_PACKAGES) and method != names.RUN_SYNC
    return CALLBACK if is_consumer or is_of_library else None


def _store_factories(symbols: SymbolIndex, roots: Roots) -> Iterator[tuple[str, str]]:
    """Yield the functions that an application, or its state, is given to make a store, each after its module."""
    for reference in roots.graph.references:
        args = () if reference.receiver is None else reference.receiver.args
        options = {arg.keyword.value for arg in args if arg.keyword and arg.value in {reference.node, reference.call}}
        if names.STORE_FACTORY_OPTION in options:
            yield reference.module, reference.function
    for target, value in roots.graph.code.stored:
        if isinstance(target, libcst.Attribute) and target.attr.value == names.STORE_FACTORY_OPTION:
            for info in symbols.functions_behind(value.node, value.scope):
                yield value.module, info.name


def is_run_in_thread(reference: ValueReference, symbols: SymbolIndex) -> bool:
    """Tell whether what a function is given to calls it in another thread."""
    call = reference.receiver
    if call is None:
        return False
    name = symbols.resolve(call.func, symbols.scope_named(reference.holder, reference.module, reference.span))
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
    if (reason := _by_decorator(info)) is not None:
        return reason
    reason = _of_generator(info, symbols, roots) if info.is_generator else None
    return reason if names.CACHES.isdisjoint(info.decorators) else CACHED


def _by_decorator(info: FunctionInfo) -> str | None:
    """Return the reason that a decorator gives, but for one that keeps results."""
    if not PROPERTIES.isdisjoint(info.decorators) or is_accessor(info.node):
        return PROPERTY
    if given := [GIVEN_TO[decorator] for decorator in info.decorators if decorator in GIVEN_TO]:
        return given[0]
    if any(is_finalizer(decorator.decorator) for decorator in info.node.decorators):
        return FINALIZER
    for package, reason in (("pydantic.", VALIDATOR), ("sqlalchemy.", SQLALCHEMY)):
        if any(name.startswith(package) and name not in names.COROUTINE_DECORATORS for name in info.decorators):
            return reason
    return None


def _of_generator(info: FunctionInfo, symbols: SymbolIndex, roots: Roots) -> str | None:
    if {DEPENDENCY, FIXTURE}.isdisjoint(roots.async_reasons.get(info.name, ())):
        return GENERATOR
    delegates = _Delegates()
    info.node.body.visit(delegates)
    if delegates.found or symbols.raw_functions[info.scope].returned:
        return DELEGATING
    # pytest does not read the generator then: ``with`` in the test does.
    is_managed = names.CONTEXT_MANAGER in info.decorators and FIXTURE in roots.async_reasons[info.name]
    return MANAGED if is_managed else None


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
